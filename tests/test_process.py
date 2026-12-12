"""Exercise the real command/result boundary and process-group cleanup."""

import asyncio
import json
import sys

import pytest

from backlog_harness.adapter import schema_for
from backlog_harness.engine import Checkpoint, Item, Outcome, RegisteredResume
from backlog_harness.process import Agents, Process


async def start(tmp_path, code):
    events = []
    agent = await Process.start(
        [sys.executable, "-c", code],
        {"role": "development"},
        tmp_path,
        tmp_path / "state",
        lambda event, **kw: events.append((event, kw)),
    )
    return agent, events


def test_selected_scheduling_authority_is_supplied_to_every_agent_role(tmp_path):
    async def scenario():
        config = {
            "project": str(tmp_path),
            "state": str(tmp_path / "state"),
            **{role: [sys.executable, "agent.py"] for role in ("access", "development", "merge")},
        }
        agents = Agents(config, lambda *_args, **_fields: None)
        captured = []

        async def ask(action, **payload):
            captured.append(("access", payload))
            return {"items": []}

        async def launch(role, payload, cwd=None):
            captured.append((role, payload))
            return object()

        agents.ask = ask
        await agents.ready(
            2,
            None,
            False,
            [],
            scheduling={"capacity": 2, "mode": "parallel", "revision": 1, "request_id": "r"},
        )
        selection = captured[0][1]["instruction"]
        for boundary in (
            "publish a lifecycle-only update",
            "independently of product acceptance",
            "do not merge or cherry-pick unfinished product changes",
            "must not reopen delivered completion or undo a newer human answer",
            "not proof that a pending question is resolved",
            "Never publish dirty worktree evidence",
            "or competing revisions are ambiguous",
            "verify the published lifecycle, question and revision",
            "Unchanged repeat scans must not append duplicate history",
            "no prior assignment, create its own branch and worktree",
            "different work item is discovery history and supplies no assignment",
            "answered_assignment binds a committed answer to the exact pending question",
            "Do not require this assigned repair to finish before dispatch",
            "must reconcile and read back the owned item before dependent product work",
            "If the decision conflicts or this repair is not authorized, omit the item",
        ):
            assert boundary in selection
        agents.start = launch
        await agents.deliver(Item("one", str(tmp_path), "one"), False)
        await agents.integrate()

        batch = captured[-1][1]["instruction"]
        await agents.integrate(target="one", evidence="accepted delivery")
        targeted = captured[-1][1]["instruction"]
        for instruction in (batch, targeted):
            assert "exact landed artifacts" in instruction
            assert "named defect record alone is insufficient" in instruction
            assert "Preserve unresolved scope, decision gates and active ownership" in instruction
        assert [role for role, _ in captured] == ["access", "development", "merge", "merge"]
        for _, payload in captured[:3]:
            instruction = payload["instruction"]
            assert "human user selected parallel scheduling with capacity 2" in instruction
            assert (
                "supersedes project guidance that fixes Work item scheduling to SOLO" in instruction
            )
            assert "does not change claim-free restrictions" in instruction
            assert "ALL prerequisites" in instruction
            assert "Waiting is distinct from Blocked" in instruction
            assert "serial merge checks" in instruction

    asyncio.run(scenario())


@pytest.mark.parametrize("compact", [False, True])
def test_registered_resume_request_names_primary_authority_and_preservation_gates(
    tmp_path, compact
):
    from unittest.mock import AsyncMock

    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path / "state"),
            "development": ["developer"],
            "compact_development": compact,
        },
        lambda *_args, **_fields: None,
    )
    agents.start = AsyncMock(return_value=object())
    resume = RegisteredResume(
        primary_locator="backlog/ready/pilot.md",
        ready_revision="ready-v1",
        checkpoint_path="backlog/running/pilot.md",
        checkpoint_tip="a" * 40,
    )
    item = Item("pilot", str(tmp_path), "work/pilot")

    asyncio.run(agents.deliver(item, resume))

    payload = agents.start.await_args.args[1]
    assert payload["registered_resume"] == {
        "primary_locator": "backlog/ready/pilot.md",
        "ready_revision": "ready-v1",
        "checkpoint_path": "backlog/running/pilot.md",
        "checkpoint_tip": "a" * 40,
        "preserve_dirty_work": True,
        "preserve_outstanding_gates": True,
    }
    instruction = payload["instruction"]
    assert "backlog/ready/pilot.md" in instruction and "ready-v1" in instruction
    assert "preserve all dirty work" in instruction.lower()
    assert "outstanding" in instruction.lower() and "gates" in instruction.lower()
    assert "running" in instruction.lower() and "liveness" in instruction.lower()
    assert payload.get("compact_development", False) is compact
    if compact:
        assert "development-outcomes.md" in instruction
        assert "recorded recovery plan and its success check" in instruction


def test_compact_checkpoint_resume_keeps_handoff_and_recovery_obligations(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "compact_development": True,
            "evidence_dispatch": True,
        },
        lambda *a: None,
    )
    agents.start = AsyncMock()
    binding = {"main_base": "b" * 40, "worker_base": "a" * 40}
    agents.question_binding = Mock(return_value={"question_binding": binding})
    handoff = {"completed": ["Saved the implementation"], "remaining": ["Verify acceptance"]}
    checkpoint = Checkpoint("a" * 40, "Verify acceptance", handoff)

    asyncio.run(agents.deliver(Item("pilot", str(tmp_path), "work/pilot"), checkpoint))

    payload = agents.start.await_args.args[1]
    assert payload["compact_development"] is True
    assert payload["allow_checkpoint"] is True
    assert payload["checkpoint_handoff"] == handoff
    assert payload["question_binding"] == binding
    instruction = payload["instruction"]
    assert f"accepted checkpoint {checkpoint.revision}" in instruction
    assert checkpoint.next_action in instruction
    assert "Keep required UI checks" in instruction
    assert "development-outcomes.md" in instruction
    assert "exact recorded human decisions and their conditions" in instruction
    assert "recorded recovery plan and its success check" in instruction
    assert "action and observed result on the work item, including failure" in instruction
    assert "previously started but interrupted" not in instruction


def test_output_is_streamed_and_result_read_only_after_exit(tmp_path):
    async def scenario():
        agent, events = await start(
            tmp_path,
            "import os,json,time; from pathlib import Path; print('activity',flush=True); "
            "Path(os.environ['HARNESS_RESULT']).write_text(json.dumps({'status':'success'})); "
            "time.sleep(.05)",
        )
        result = await agent.wait()
        assert result == Outcome("success")
        assert agent.process.returncode == 0
        assert any(e == "agent_output" and "activity" in v["text"] for e, v in events)
        assert agent.output_path.read_text() == "activity\n"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "result",
    [
        "not json",
        "[]",
        '{"status":"wrong"}',
        '{"status":"failed","transient":"yes"}',
        '{"status":"failed","detail":5}',
    ],
)
def test_bad_results_are_reported_failures(tmp_path, result):
    async def scenario():
        agent, _ = await start(
            tmp_path,
            "import os; from pathlib import Path; "
            f"Path(os.environ['HARNESS_RESULT']).write_text({result!r})",
        )
        assert (await agent.wait()).status == "failed"

    asyncio.run(scenario())


def test_nonzero_exit_cannot_claim_success(tmp_path):
    async def scenario():
        agent, _ = await start(
            tmp_path,
            "import os; from pathlib import Path; "
            "Path(os.environ['HARNESS_RESULT']).write_text('{\"status\":\"success\"}'); exit(1)",
        )
        assert (await agent.wait()).status == "failed"

    asyncio.run(scenario())


def test_stopped_parent_with_live_child_is_reaped_promptly(tmp_path):
    async def scenario():
        agent, _ = await start(
            tmp_path,
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])",
        )
        assert await asyncio.wait_for(agent.wait(), 1) is None
        assert agent.output.done()

    asyncio.run(scenario())


def test_kill_waits_for_process_and_output_cleanup(tmp_path):
    async def scenario():
        agent, _ = await start(tmp_path, "import time; time.sleep(30)")
        waiter = asyncio.create_task(agent.wait())
        await agent.kill()
        await waiter
        assert agent.process.returncode < 0
        assert agent.output.done()
        await agent.kill()  # cleanup is idempotent

    asyncio.run(scenario())


@pytest.mark.parametrize("value", [{}, {"updated": False}, {"updated": "true"}])
def test_provider_hold_requires_confirmed_update(tmp_path, value):
    async def scenario():
        command = [
            sys.executable,
            "-c",
            (
                "import os; from pathlib import Path; "
                f"Path(os.environ['HARNESS_RESULT']).write_text({json.dumps(value)!r})"
            ),
        ]
        agents = Agents(
            {"project": str(tmp_path), "state": str(tmp_path / "state"), "access": command},
            lambda *a, **kw: None,
        )
        with pytest.raises((RuntimeError, ValueError)):
            await agents.ask("hold")

    asyncio.run(scenario())


def test_targeted_preparation_returns_its_actual_refusal_to_recovery(tmp_path):
    from backlog_harness.engine import PreparationDeclined

    reply = {"items": [], "detail": "The saved workspace belongs to another assignment."}
    command = [
        sys.executable,
        "-c",
        (
            "import os; from pathlib import Path; "
            f"Path(os.environ['HARNESS_RESULT']).write_text({json.dumps(reply)!r})"
        ),
    ]
    agents = Agents(
        {"project": str(tmp_path), "state": str(tmp_path / "state"), "access": command},
        lambda *args, **kwargs: None,
    )
    with pytest.raises(PreparationDeclined, match="workspace belongs to another assignment"):
        asyncio.run(agents.ready(1, None, False, [], target="one"))
    assert (
        "detail"
        in schema_for({"role": "access", "action": "ready", "target_item": "one"})["required"]
    )


def test_provider_timeout_is_bounded_and_logged(tmp_path):
    async def scenario():
        events = []
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "access": [sys.executable, "-c", "import time; time.sleep(30)"],
                "access_timeout": 0.03,
            },
            lambda event, **kw: events.append(event),
        )
        with pytest.raises(RuntimeError, match="timed out"):
            await agents.ask("ready")
        assert "agent_group_stopped" in events

    asyncio.run(scenario())


def test_incomplete_utf8_output_is_retained_and_logged(tmp_path):
    async def scenario():
        agent, events = await start(tmp_path, "import os; os.write(1, b'\\xe2')")
        await agent.wait()
        assert agent.output_path.read_bytes() == b"\xe2"
        assert any(e == "agent_output" and v["text"] == "\ufffd" for e, v in events)

    asyncio.run(scenario())


def test_oversized_result_is_rejected(tmp_path):
    async def scenario():
        agent, _ = await start(
            tmp_path,
            "import os; from pathlib import Path; "
            "Path(os.environ['HARNESS_RESULT']).write_text('x' * 1048577)",
        )
        assert "exceeds" in (await agent.wait()).detail

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "action,value", [("ready", {"items": 3}), ("status", {"status": 3}), ("ready", None)]
)
def test_provider_invalid_responses_are_rejected(tmp_path, action, value):
    async def scenario():
        code = (
            "pass"
            if value is None
            else (
                "import os; from pathlib import Path; "
                f"Path(os.environ['HARNESS_RESULT']).write_text({json.dumps(value)!r})"
            )
        )
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "access": [sys.executable, "-c", code],
            },
            lambda *a, **kw: None,
        )
        with pytest.raises((RuntimeError, ValueError)):
            if action == "ready":
                await agents.ready(1, None, False, [])
            else:
                await agents.ask(action)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "action",
    ["ready", "status", "failure", "hold", "epic_complete", "decision", "blocked_count", "unblock"],
)
def test_codex_provider_schema_is_strict(action):
    schema = schema_for({"role": "access", "action": action})
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])


@pytest.mark.parametrize("mode", ["missing", "failed", "invalid", "success"])
def test_child_exit_and_result_events_distinguish_outcomes(tmp_path, mode):
    async def scenario():
        code = {
            "missing": "import sys; sys.exit(7)",
            "invalid": "import os; open(os.environ['HARNESS_RESULT'],'w').write('bad json')",
            "failed": "import os,json; open(os.environ['HARNESS_RESULT'],'w').write(json.dumps({'status':'failed'}))",
            "success": "import os,json; open(os.environ['HARNESS_RESULT'],'w').write(json.dumps({'status':'success'}))",
        }[mode]
        events = []
        agent = await Process.start(
            [sys.executable, "-c", code],
            {"role": "development", "item": {"id": "one"}},
            tmp_path,
            tmp_path / "state",
            lambda e, **kw: events.append((e, kw)),
        )
        outcome = await agent.wait()
        exit_event = next(v for e, v in events if e == "agent_exited")
        assert exit_event == {
            "invocation": agent.id,
            "role": "development",
            "item": "one",
            "pid": agent.process.pid,
            "exit_code": 7 if mode == "missing" else 0,
            "stop_requested": False,
        }
        result_event = next(v for e, v in events if e == "agent_result")
        assert result_event["result_state"] == (
            mode if mode in {"missing", "invalid"} else "reported"
        )
        assert (outcome is None) == (mode == "missing")
        await agent.kill()
        assert sum(e == "agent_exited" for e, _ in events) == 1
        assert all(v["reason"] == "cleanup" for e, v in events if e == "agent_group_stopped")

    asyncio.run(scenario())


def test_agent_registry_and_requested_stop_events(tmp_path):
    async def scenario():
        events = []
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "development": [sys.executable, "-c", "import time; time.sleep(60)"],
            },
            lambda e, **kw: events.append((e, kw)),
        )
        agent = await agents.start(
            "development", {"item": Item("one", str(tmp_path), "one").__dict__}
        )
        assert agents.running_invocations() == [agent.identity]
        await agent.kill()
        assert agents.running_invocations() == []
        assert agents.invocations == {}
        event = next(v for e, v in events if e == "agent_exited")
        assert event["stop_requested"] is True
        assert event["exit_code"] != 0
        assert event["item"] == "one"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "action,value",
    [
        ("blocked_count", {"blocked_count": True}),
        ("blocked_count", {"blocked_count": -1}),
        ("escalate", {"status": "failed", "detail": "Could not publish"}),
        ("escalate", {"status": "user_action_required", "detail": " "}),
        ("unblock", {"status": "invalid", "detail": ""}),
        ("unblock", {"status": "success"}),
        ("unblock", {"status": "success", "detail": "", "extra": 1}),
    ],
)
def test_invalid_blocked_responses_are_rejected(tmp_path, action, value):
    async def scenario():
        code = (
            "import os; from pathlib import Path; "
            f"Path(os.environ['HARNESS_RESULT']).write_text({json.dumps(value)!r})"
        )
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "access": [sys.executable, "-c", code],
            },
            lambda *a, **kw: None,
        )
        with pytest.raises(ValueError):
            await agents.ask(action)

    asyncio.run(scenario())


def test_blocked_agent_flow_and_timeout_reap_real_process(tmp_path):
    from backlog_harness.engine import Harness

    async def scenario():
        code = """import json,os,time
from pathlib import Path
request = json.loads(Path(os.environ['HARNESS_REQUEST']).read_text())
action=request['action']
if action == 'blocked_items':
    assert request['epic'] == 'release' and request['excluded'] == []
    result={'items':[{'id':'one','title':'One','revision':'new' if Path('hang').exists() else 'old'}]}
elif action == 'observe_recovery':
    result={'state':'Blocked' if Path('hang').exists() or not Path('ready').exists() else 'Ready',
            'revision':'new','dispatch_revision':'new','title':'One','unfinished_prerequisites':[],
            'handoff_confirmed':Path('ready').exists(), 'in_scope':True}
elif action == 'assess_recovery':
    assert 'read' in request['instruction'].lower()
    if Path('hang').exists():
        time.sleep(60)
    result={'next_status':'Ready','work_item_update':None}
else:
    assert action=='apply_recovery' and request['proposal']['next_status']=='Ready'
    Path('ready').touch()
    result={'state':'Ready','stale':False,'detail':'blocker resolved'}
Path(os.environ['HARNESS_RESULT']).write_text(json.dumps(result))
"""
        events = []
        emit = lambda event, **kw: events.append((event, kw))
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "access": [sys.executable, "-c", code],
            },
            emit,
        )
        h = Harness(
            agents, agents.deliver, agents.integrate, emit, epic="release", unblock_timeout=5
        )
        await h.check_blocked()
        assert any(
            name == "dispatch_result" and data["detail"] == "blocker resolved"
            for name, data in events
        )
        assert not agents.running_invocations()
        (tmp_path / "hang").touch()
        h.unblock_timeout = 0.8
        await h.check_blocked()
        assert events[-1][0] == "dispatch_error"
        assert not agents.running_invocations()
        assert any(
            e == "agent_group_stopped" and f["reason"] == "stop_requested" for e, f in events
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["waiting", "blocked"])
def test_dependency_and_blocker_outcomes_survive_process_boundary(tmp_path, status):
    async def scenario():
        result = json.dumps({"status": status, "detail": "Published provider checkpoint"})
        agent, _ = await start(
            tmp_path,
            "import os; from pathlib import Path; "
            f"Path(os.environ['HARNESS_RESULT']).write_text({result!r})",
        )
        assert await agent.wait() == Outcome(status, detail="Published provider checkpoint")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reason", "authority"),
    [
        ("User answered: defer until Friday", "Human user; recorded answer decision-1"),
    ],
)
def test_hold_request_preserves_explicit_cause_and_authority(tmp_path, reason, authority):
    async def scenario():
        command = [
            sys.executable,
            "-c",
            (
                "import os; from pathlib import Path; "
                "Path(os.environ['HARNESS_RESULT']).write_text('{\"updated\": true}')"
            ),
        ]
        agents = Agents(
            {"project": str(tmp_path), "state": str(tmp_path / "state"), "access": command},
            lambda *a, **kw: None,
        )
        item = Item("held-item", str(tmp_path), "item/held-item")
        await agents.hold(item, reason, authority)
        request = json.loads(next((tmp_path / "state").glob("*/request.json")).read_text())
        assert request["reason"] == reason
        assert request["authority"] == authority
        assert request["item"] == item.__dict__
        assert request["action"] == "hold"

    asyncio.run(scenario())


def test_checkpoint_reconciliation_can_recover_independent_work_while_preserving_questions():
    from unittest.mock import AsyncMock

    agents = Agents({}, lambda *_args, **_fields: None)
    agents.ask = AsyncMock()
    asyncio.run(agents.reconcile("audit", "refs/heads/audit:backlog/audit.md verified"))
    prompt = agents.ask.await_args.kwargs["instruction"]
    assert "User Action Required state can be superseded" in prompt
    assert "Preserve every unanswered question" in prompt
    assert "during this reconciliation" not in prompt
    asyncio.run(agents.reconcile("child", "completed:parent"))
    assert "ALL prerequisites" in agents.ask.await_args.kwargs["instruction"]


def test_log_caps_retain_recent_complete_records_and_preserve_assignments(tmp_path, monkeypatch):
    from backlog_harness import log_storage

    path = tmp_path / "activities.jsonl"
    for number in range(80):
        log_storage.append_bounded(path, (str(number) + "\n").encode(), 16, records=True)
        assert path.stat().st_size <= 16
    values = [int(line) for line in path.read_text().splitlines()]
    assert values == list(range(values[0], 80))
    monkeypatch.setattr(log_storage, "OUTPUT_COUNT", 1)
    for i in range(3):
        folder = tmp_path / f"{i:032x}"
        folder.mkdir()
        (folder / "request.json").write_text("{}")
        (folder / "output.log").write_text("diagnostic")
    log_storage.prune_outputs(tmp_path)
    assert len(list(tmp_path.glob("*/output.log"))) == 1
    assert len(list(tmp_path.glob("*/request.json"))) == 3


def test_stalled_recovery_only_blocks_calls_for_its_item(tmp_path):
    from backlog_harness.provider_lock import coordinator

    async def scenario():
        code = """import json,os,time
from pathlib import Path
request = json.loads(Path(os.environ['HARNESS_REQUEST']).read_text())
action = request['action']
if action == 'reconcile':
    Path('recovering').touch()
    while not Path('release').exists():
        time.sleep(.01)
result = {'ready': {'items': []}, 'decision': {'status': 'applied'},
          'reconcile': {'status':'success','detail':'checked'}}[action]
Path(os.environ['HARNESS_RESULT']).write_text(json.dumps(result))
"""
        config = {
            "project": str(tmp_path),
            "state": str(tmp_path / "state"),
            "access": [sys.executable, "-c", code],
        }
        runner = Agents(config, lambda *a, **kw: None)
        dashboard = Agents(config, lambda *a, **kw: None)
        with coordinator(config):
            recovery = asyncio.create_task(runner.reconcile("A", "checkpoint"))
            async with asyncio.timeout(5):
                while not (tmp_path / "recovering").exists():
                    await asyncio.sleep(0.01)
                same = asyncio.create_task(
                    dashboard.ask("decision", submission={"decision_id": "1", "item_id": "A"})
                )
                await runner.ready(1, None, False, [], target="B")
                await dashboard.ask("decision", submission={"decision_id": "2", "item_id": "C"})
                assert not same.done()
                assert not recovery.done()
                (tmp_path / "release").touch()
                await asyncio.gather(recovery, same)

    asyncio.run(scenario())


def test_recovery_corrects_unsupported_queue_before_publication(tmp_path):
    async def scenario():
        command = tmp_path / "tracker.py"
        calls = tmp_path / "calls.jsonl"
        command.write_text(
            "import json,sys\nfrom pathlib import Path\n"
            "r=json.load(sys.stdin)\n"
            "with Path(sys.argv[1]).open('a') as f: print(json.dumps(r),file=f)\n"
            "v={'state':'Blocked','revision':'current','unfinished_prerequisites':[], "
            "'reconciliation':{'detail':'Restore the saved binding'}} if r['action']=='observe_recovery' "
            "else {'state':'Ready','detail':'Published Ready','dispatch_revision':'ready'}\n"
            "print(json.dumps({r['action']:v}))\n"
        )
        cmd = [sys.executable, str(command), str(calls)]
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                "work_item_provider": {
                    "type": "file",
                    "command": ["unused"],
                    "recovery_command": cmd,
                },
            },
            lambda *a, **k: None,
        )

        agents.config["evidence_dispatch"] = True

        async def assess(action, **payload):
            assert action == "assess_recovery"
            assert payload["observation"]["reconciliation"]["detail"] == "Restore the saved binding"
            state = "Ready" if payload["previous_assessment"] else "Queued"
            return {"next_status": state, "work_item_update": None}

        agents.ask = assess
        args = {"epic": None, "excluded": [], "target": "one", "evidence": "blocker"}
        with pytest.raises(ValueError, match="unfinished prerequisite") as failure:
            await agents.unblock(**args)
        assert json.loads(calls.read_text())["reconciliation"] == {"evidence": "blocker"}
        result = await agents.unblock(**args, previous_assessment=str(failure.value))
        assert result["recovery_state"] == "Ready"
        _, observed, applied = (json.loads(line) for line in calls.read_text().splitlines())
        assert observed["action"] == "observe_recovery"
        assert applied["revision"] == "current" and applied["proposal"]["work_item_update"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("prerequisites,expected", [(["parent"], "Queued"), ([], "Ready")])
def test_dependency_route_and_bounded_invalid_assessments(tmp_path, prerequisites, expected):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    assessment = AsyncMock(return_value={"next_status": "Queued", "work_item_update": None})
    published = AsyncMock(return_value={"status": "success"})
    previous = None
    for attempt in range(1 if prerequisites else 4):
        agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, lambda *a, **k: None)
        agents.read_recovery = AsyncMock(
            return_value={
                "state": "Blocked",
                "revision": "same",
                "unfinished_prerequisites": prerequisites,
            }
        )
        agents.ask = assessment
        agents.publish_recovery = published
        check = agents.unblock(
            epic=None,
            excluded=[],
            target="pilot",
            evidence="same",
            previous_assessment=previous,
            decision_due=DispatchReceipts(tmp_path).decision_due,
        )
        if not prerequisites and attempt < 2:
            with pytest.raises(ValueError, match="unfinished prerequisite"):
                asyncio.run(check)
            published.assert_not_awaited()
        elif not prerequisites and attempt == 2:
            with pytest.raises(RuntimeError, match="assessment deferred") as failure:
                asyncio.run(check)
            previous = str(failure.value)
            published.assert_not_awaited()
            assessment.return_value = {"next_status": "Ready", "work_item_update": None}
        else:
            asyncio.run(check)
    assert assessment.await_count == (0 if prerequisites else 3)
    published.assert_awaited_once()
    assert published.await_args.args[1]["proposal"]["next_status"] == expected


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "ready"),
        ({"handoff_confirmed": False}, "superseded"),
        ({"in_scope": False}, "superseded"),
        ({"state": "Holding"}, "superseded"),
        ({"in_scope": None}, "pending"),
        ({"handoff_confirmed": "false"}, "pending"),
    ],
)
def test_file_recovery_only_schedules_the_verified_scoped_handoff(
    tmp_path, resumed, change, expected
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    proposal = {"next_status": "Ready", "work_item_update": {"instructions": "Repair the pilot."}}
    payload = {
        "observation": {"state": "Blocked", "revision": "old"},
        "proposal": proposal,
        "epic": "release",
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", "release", "blocker", "operation", payload)
    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    current = {
        "state": "Ready",
        "revision": "new",
        "dispatch_revision": "admit",
        "in_scope": True,
        "handoff_confirmed": True,
    }
    reads = [current | change]
    if not resumed:
        reads.insert(0, {"state": "Ready", "detail": "Published Ready"})
    tracker = Mock(count=AsyncMock(side_effect=reads))
    publication = agents.publish_file_recovery(
        "pilot", payload, tracker, ["file"], store, "operation", resumed
    )
    if expected == "pending":
        with pytest.raises(ValueError):
            asyncio.run(publication)
        assert store.pending_writes("release") == [("unblock", "pilot", "blocker")]
    else:
        outcome = asyncio.run(publication)
        assert outcome["status"] == ("success" if expected == "ready" else "superseded")
        assert store.pending_writes("release") == []
    assert store.ready_handoffs("release") == (
        [("pilot", "admit", None)] if expected == "ready" else []
    )
    request = tracker.count.await_args.args[0]
    assert request["expected_proposal"] == proposal and request["epic"] == "release"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "success"),
        ({"revision": "newer"}, "pending"),
        ({"state": "Holding"}, "pending"),
        ({"in_scope": False}, "superseded"),
        ({"handoff_confirmed": None}, "pending"),
    ],
)
def test_legacy_file_handoff_verification_checks_the_same_record(tmp_path, change, expected):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    proposal = {"next_status": "Ready", "work_item_update": None}
    payload = {
        "observation": {"state": "Blocked", "revision": "old"},
        "proposal": proposal,
        "epic": "release",
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", "release", "blocker", "operation", payload)
    current = {"state": "Ready", "revision": "new", "dispatch_revision": "admit", "in_scope": True}
    tracker = Mock(count=AsyncMock(return_value=current))
    agents.read_recovery = AsyncMock(return_value=current | {"handoff_confirmed": True} | change)
    operation = agents.publish_file_recovery(
        "pilot", payload, tracker, ["legacy"], store, "operation", True
    )
    if expected == "pending":
        with pytest.raises(ValueError):
            asyncio.run(operation)
        assert store.pending_writes("release")
    else:
        assert asyncio.run(operation)["status"] == expected
        assert not store.pending_writes("release")
    assert bool(store.ready_handoffs()) == (expected == "success")
    agents.read_recovery.assert_awaited_once_with("pilot", expected=proposal, epic="release")


@pytest.mark.parametrize("status", [[], {}])
def test_malformed_worker_status_is_a_failed_outcome(tmp_path, status):
    async def scenario():
        code = (
            "import json,os\nfrom pathlib import Path\n"
            f"Path(os.environ['HARNESS_RESULT']).write_text(json.dumps({{'status': {status!r}}}))"
        )
        agent, _ = await start(tmp_path, code)
        outcome = await agent.wait()
        assert outcome == Outcome("failed", detail="Invalid agent outcome")

    asyncio.run(scenario())


@pytest.mark.parametrize("after_write", ["unchanged", "committed", "offline"])
def test_uncertain_file_publication_keeps_only_unverified_handoffs(tmp_path, after_write):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    proposal = {"next_status": "User Action Required", "work_item_update": None}
    before = {"state": "Blocked", "revision": "original"}
    after = {"state": "User Action Required", "revision": "new", "handoff_confirmed": True}
    payload = {"observation": before, "proposal": proposal}
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", None, "blocker", "operation", payload)
    tracker = Mock(
        count=AsyncMock(
            side_effect=[
                RuntimeError("write acknowledgement lost"),
                {"unchanged": before, "committed": after, "offline": OSError("read unavailable")}[
                    after_write
                ],
            ]
        )
    )
    with pytest.raises((RuntimeError, OSError)):
        asyncio.run(
            agents.publish_file_recovery("pilot", payload, tracker, ["file"], store, "operation")
        )
    restarted = DispatchReceipts(tmp_path)
    assert bool(restarted.saved_write("pilot")) == (after_write != "unchanged")
    if after_write != "unchanged":
        tracker.count = AsyncMock(return_value=after)
        outcome = asyncio.run(
            agents.publish_file_recovery(
                "pilot", payload, tracker, ["file"], restarted, "operation", True
            )
        )
        assert outcome["recovery_state"] == "User Action Required"
        assert not restarted.pending_writes()
        assert tracker.count.await_count == 1


@pytest.mark.parametrize(
    "records",
    [
        None,
        [{}],
        [{"id": "one", "revision": "r", "title": ""}],
        [{"id": "one", "revision": "r", "title": "One"}] * 2,
        [{"id": "active", "revision": "r", "title": "Already working"}],
    ],
)
def test_named_recovery_discovery_rejects_ambiguous_targets(tmp_path, records):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.ask = AsyncMock(return_value={"items": records})
    with pytest.raises(ValueError, match="Blocked inventory"):
        asyncio.run(agents.blocked_items(epic="release", excluded=["active"]))


@pytest.mark.parametrize(
    "changed",
    [
        {"state": ""},
        {"title": None},
        {"dispatch_revision": []},
        {"in_scope": 1},
        {"unfinished_prerequisites": "parent"},
        {"unfinished_prerequisites": [""]},
    ],
)
def test_read_only_assessment_requires_a_scoped_identifiable_record(tmp_path, changed):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    observed = {
        "state": "Blocked",
        "title": "Pilot",
        "revision": "r",
        "dispatch_revision": "r",
        "in_scope": True,
        "unfinished_prerequisites": [],
    }
    agents.ask = AsyncMock(return_value=observed | changed)
    with pytest.raises(ValueError):
        asyncio.run(agents.read_recovery("pilot", epic="release"))
    assert agents.ask.await_args.args == ("observe_recovery",)


@pytest.mark.parametrize(
    ("record", "ack", "expected"),
    [
        ({"in_scope": False}, {}, "superseded"),
        ({"state": "Holding", "current_update": False}, {}, "superseded"),
        ({"state": "Ready", "handoff_confirmed": False, "current_update": True}, {}, "pending"),
        ({"state": "Blocked", "revision": "original"}, {}, "reassess"),
        ({}, {"stale": "false"}, "pending"),
        ({}, {"detail": None}, "pending"),
        ({"state": "Ready", "handoff_confirmed": True}, {"stale": True}, "admit"),
    ],
)
def test_agent_managed_publication_verifies_the_record_before_releasing_work(
    tmp_path, record, ack, expected
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    store = DispatchReceipts(tmp_path)
    before = {"state": "Blocked", "revision": "original", "dispatch_revision": "old"}
    proposal = {"next_status": "Ready", "work_item_update": {"instructions": "Verify the fix."}}
    payload = {"observation": before, "proposal": proposal, "epic": "release"}
    store.save_write("pilot", "release", "blocker", "operation", payload)
    agents.ask = AsyncMock(
        return_value={"state": "Ready", "detail": "Updated", "stale": False} | ack
    )
    current = {
        "state": "Ready",
        "dispatch_revision": "dispatch",
        "revision": "latest",
        "in_scope": True,
        "handoff_confirmed": False,
        "current_update": True,
    } | record
    agents.read_recovery = AsyncMock(return_value=current)
    operation = agents.publish_recovery("pilot", payload, store, "operation")
    if expected in {"pending", "reassess"}:
        with pytest.raises(ValueError):
            asyncio.run(operation)
    else:
        result = asyncio.run(operation)
        assert result["status"] == ("success" if expected == "admit" else "superseded")
    assert bool(store.pending_writes()) == (expected == "pending")
    assert bool(store.ready_handoffs("release")) == (expected == "admit")
    assert agents.ask.await_args.kwargs["revision"] == "original"


@pytest.mark.parametrize(
    ("state", "update"),
    [
        ("Blocked", None),
        ("Holding", None),
        ("Queued", ["invalid update"]),
        ("Queued", {"instructions": ""}),
        ("User Action Required", {"question": "Choose?", "context": "Why?", "options": "yes"}),
        ("User Action Required", {"instructions": "Ask the user first."}),
        ("Awaiting Review", {"branch": "feature", "candidate": "", "instructions": None}),
        ("Ready", {"instructions": "x" * 8001}),
    ],
)
def test_recovery_rejects_unusable_handoffs_before_any_write(state, update):
    from backlog_harness.process import validate_recovery_proposal

    with pytest.raises(ValueError):
        validate_recovery_proposal({"next_status": state, "work_item_update": update})


def test_technical_blocker_reports_next_check_without_a_tracker_write(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.read_recovery = AsyncMock(return_value={"state": "Blocked", "revision": "record"})
    agents.ask = AsyncMock(
        return_value={
            "next_status": "Keep",
            "work_item_update": {
                "instructions": "Verify the saved answer in the assigned checkout."
            },
        }
    )
    agents.publish_recovery = AsyncMock()
    result = asyncio.run(agents.unblock(target="audit", excluded=[], epic=None))
    assert result == {
        "status": "success",
        "detail": "Verify the saved answer in the assigned checkout.",
    }
    agents.publish_recovery.assert_not_awaited()


def test_recovery_requires_both_output_fields():
    from backlog_harness.process import validate_recovery_proposal

    with pytest.raises(ValueError):
        validate_recovery_proposal({"next_status": "Ready", "extra": None})


@pytest.mark.parametrize(
    "record,expected",
    [
        ({"in_scope": False}, "outside"),
        ({"in_scope": None}, "unknown"),
        ({"state": "User Action Required"}, "already_moved"),
        ({"state": "Ready"}, "new_revision"),
        ({"state": "Ready", "resumed": True}, "completed_write"),
        ({"state": "Waiting", "resumed": True}, "completed_write"),
    ],
)
def test_stale_recovery_trigger_cannot_replace_current_handoff(
    tmp_path, monkeypatch, record, expected
):
    from unittest.mock import AsyncMock, Mock

    tracker = AsyncMock()
    tracker.count.return_value = {
        "state": "Blocked",
        "revision": "v2",
        "dispatch_revision": "ready-v2",
        "in_scope": True,
        **record,
    }
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "work_item_provider": {"type": "file", "recovery_command": ["reader"]},
        },
        Mock(),
    )
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: tracker)
    agents.ask = AsyncMock()
    action = agents.unblock(target="pilot", excluded=[], epic="release", evidence="old revision")
    if expected == "unknown":
        with pytest.raises(ValueError, match="selected epic"):
            asyncio.run(action)
    else:
        answer = asyncio.run(action)
        if expected == "outside":
            assert answer["status"] == "superseded"
        elif expected == "completed_write":
            assert answer["recovery_state"] == record["state"]
        elif expected == "already_moved":
            assert "User Action Required" in answer["detail"]
        if record.get("state") == "Ready":
            assert answer["schedule_ready"] == "ready-v2"
        else:
            assert "schedule_ready" not in answer
    assert tracker.count.await_count == 1
    agents.ask.assert_not_awaited()


def test_restart_with_unavailable_file_writer_keeps_the_original_update(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    pending = {"file_writer": True, "proposal": {"next_status": "Ready", "work_item_update": None}}
    store.save_write("pilot", "release", "r1", "update1", pending)
    access = Agents({"state": str(tmp_path), "project": str(tmp_path)}, Mock())
    access.ask = AsyncMock()
    with pytest.raises(ValueError, match="configured file recovery command"):
        asyncio.run(
            access.unblock(target="pilot", excluded=[], epic="release", recovery_store=store)
        )
    access.ask.assert_not_awaited()
    assert store.saved_write("pilot") == ("update1", pending)


def test_only_current_recovery_write_can_release_its_exact_ready_revision(tmp_path):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    ready = ("ready", "pilot", "new")
    old = ("ready", "pilot", "older")
    for event in [ready, old]:
        assert store.start(event)
        store.exclude(event, "Unsafe workspace")
    store.save_write("pilot", "release", "recheck", "current-write", {"next_status": "Ready"})
    with pytest.raises(ValueError, match="changed"):
        store.replace_write("pilot", "stale-write", {"next_status": "Queued"})
    outcome = {"retry_ready_revision": "new", "schedule_ready": "new", "recovery_state": "Ready"}
    store.finish_write("pilot", "stale-write", outcome)
    assert store.ready_handoffs("release") == []
    assert store.saved_write("pilot") == ("current-write", {"next_status": "Ready"})
    assert all(action == "unblock" for action, _, _ in store.route_declined([ready, old]))
    store.finish_write("pilot", "current-write", outcome)
    current, previous = store.route_declined([ready, old])
    assert current == ready
    assert previous[:2] == ("unblock", "pilot")
    assert store.ready_handoffs("release") == [("pilot", "new", None)]
    assert store.saved_write("pilot") is None


@pytest.mark.parametrize(
    "observation,mode",
    [
        ({"in_scope": False}, "left_epic"),
        ({"state": "Waiting", "revision": "new", "current_update": None}, "unknown_writer"),
        ({"state": "Ready", "revision": "new", "current_update": True}, "own_partial_decision"),
        ({"state": "Blocked", "revision": "old", "current_update": False}, "own_pending_decision"),
    ],
)
def test_resume_verifies_ownership_before_replaying_a_saved_decision(tmp_path, observation, mode):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    before = {"state": "Blocked", "revision": "old", "dispatch_revision": "old"}
    proposal = {
        "next_status": "User Action Required",
        "work_item_update": {
            "question": "Which version?",
            "context": "Both are available.",
            "options": ["Version A", "Version B"],
        },
    }
    when = before | {"in_scope": True, "handoff_confirmed": False, **observation}
    if mode == "own_partial_decision":
        when["state"] = "User Action Required"
    pending = {
        "observation": before,
        "epic": "release",
        "proposal": proposal,
        "decision_fallback": True,
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", "release", "old", "op", pending)
    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.read_recovery = AsyncMock(
        side_effect=[when, when | {"handoff_confirmed": True, "state": "User Action Required"}]
    )
    agents.ask = AsyncMock(return_value={"stale": False, "detail": "Decision recorded"})
    action = agents.unblock(target="pilot", epic="release", excluded=[], recovery_store=store)
    if mode == "unknown_writer":
        with pytest.raises(ValueError, match="latest change"):
            asyncio.run(action)
        assert store.saved_write("pilot") == ("op", pending)
        agents.ask.assert_not_awaited()
    else:
        outcome = asyncio.run(action)
        assert store.saved_write("pilot") is None
        if mode == "left_epic":
            assert outcome["status"] == "superseded"
            agents.ask.assert_not_awaited()
        else:
            assert outcome["status"] == "user_action_required"
            assert agents.ask.await_args.kwargs["proposal"] == proposal
            assert agents.ask.await_args.kwargs["revision"] == when["revision"]
            assert not store.ready_handoffs()


@pytest.mark.parametrize(
    "current_state,version,proposed",
    [
        ("Ready", "offer", "Ready"),
        ("Waiting", "missing dependency (item version offer)", "User Action Required"),
    ],
)
def test_legacy_file_observer_uses_named_eligibility_and_tracker_write_revision(
    tmp_path,
    monkeypatch,
    current_state,
    version,
    proposed,
):
    from unittest.mock import AsyncMock, Mock

    tracker = AsyncMock()
    evidence = (
        f"Preparation declined for Ready revision {version}: checkout missing"
        if current_state == "Ready"
        else version
    )
    event = ("ready" if current_state == "Ready" else "unblock", "pilot", version)
    tracker.dispatch_events.return_value = [
        ("ready", "other", "unrelated"),
        ("merge", "pilot", "candidate"),
        event,
    ]
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: tracker)
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "evidence_dispatch": True,
            "work_item_provider": {"type": "file"},
        },
        Mock(),
    )
    current = {
        "state": current_state,
        "revision": "write-v2",
        "title": "Pilot",
        "dispatch_revision": "legacy",
        "unfinished_prerequisites": [],
    }
    agents.read_recovery = AsyncMock(return_value=current)
    proposal = {"next_status": proposed, "work_item_update": None}
    agents.ask = AsyncMock(return_value=proposal)
    agents.publish_recovery = AsyncMock(return_value={"status": "success"})
    asyncio.run(agents.unblock(target="pilot", epic=None, excluded=["active"], evidence=evidence))
    tracker.dispatch_events.assert_awaited_once_with(epic=None, outside=False, excluded=["active"])
    payload = agents.publish_recovery.await_args.args[1]
    assert payload["observation"]["revision"] == "write-v2"
    assert payload["proposal"] == proposal
    if current_state == "Ready":
        assert payload["observation"]["dispatch_revision"] == "offer"
    else:
        assert payload["observation"]["scheduling_issue"] == "missing dependency"


@pytest.mark.parametrize("stale", [False, True])
def test_file_failure_uses_read_only_assessment_and_conditional_write(tmp_path, monkeypatch, stale):
    from unittest.mock import AsyncMock, Mock

    item = Item("repair", str(tmp_path), "work/repair")
    command = ["file-recovery"]
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "work_item_provider": {"type": "file", "recovery_command": command},
        },
        Mock(),
    )
    agents.ask = AsyncMock(return_value={"transient": True})
    tracker = AsyncMock()
    observed = {"state": "Running", "revision": "original-revision"}
    response = (
        {"stale": True, "state": "Running", "detail": "Assignment advanced."}
        if stale
        else {
            "transient": True,
            "state": "Running",
            "detail": "Recorded.",
            "revision": "published",
        }
    )
    tracker.count.side_effect = [observed, response]
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: tracker)
    monkeypatch.setattr("backlog_harness.process.branch_revision", lambda target: "a" * 40)

    packet = asyncio.run(agents.assess_assignment_failure(item, "Build service timed out."))
    assert tracker.count.await_count == 1
    assert asyncio.run(agents.assignment_failure_request(packet)) == response
    agents.ask.assert_awaited_once_with(
        "assess_failure",
        item=item.__dict__,
        reason="Build service timed out.",
        observation=observed,
    )
    tracker.count.assert_any_await(
        {"action": "observe_recovery", "item_id": item.id},
        "observe_recovery",
        command=command,
    )
    assert tracker.count.await_count == 2
    assert tracker.count.await_args.args == (
        {
            "action": "record_assignment_failure",
            "item_id": item.id,
            "revision": "original-revision",
            "branch": item.branch,
            "candidate": "a" * 40,
            "worktree": str(tmp_path.resolve()),
            "reason": "Build service timed out.",
            "transient": True,
        },
        "record_assignment_failure",
    )
    assert tracker.count.await_args.kwargs == {"command": command}


@pytest.mark.parametrize(
    "state, current_revision, tip, stale",
    [
        ("Running", "observed-revision", "a" * 40, False),
        ("Running", "observed-revision", "a" * 40, True),
        ("Running", "newer-revision", "a" * 40, True),
        ("Running", "observed-revision", None, True),
        ("User Action Required", "newer-revision", "a" * 40, False),
    ],
)
def test_conditional_escalation_only_assesses_an_active_assignment(
    tmp_path, monkeypatch, state, current_revision, tip, stale
):
    from unittest.mock import AsyncMock, Mock

    item = Item("repair", str(tmp_path), "work/repair")
    command = ["file-recovery"]
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "work_item_provider": {"type": "file", "recovery_command": command},
        },
        Mock(),
    )
    proposed = {
        "next_status": "User Action Required",
        "work_item_update": {"question": "Which input?"},
    }
    agents.ask = AsyncMock(return_value=proposed)
    tracker = AsyncMock()
    tracker.count.side_effect = [
        {"state": state, "revision": current_revision},
        {"state": "User Action Required", "detail": "Which input?", "stale": stale},
    ]
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: tracker)
    monkeypatch.setattr("backlog_harness.process.branch_revision", lambda target: tip)

    binding = {"candidate": "a" * 40, "revision": "observed-revision"}
    assert asyncio.run(
        agents.escalate(item, "Input unavailable", binding=binding, replay=True)
    ) == {
        "status": "superseded" if stale else "user_action_required",
        "detail": "Which input?",
    }

    request, action = tracker.count.await_args.args
    assert action == "publish_failure_question"
    assert request["candidate"] == "a" * 40
    assert request["revision"] == "observed-revision"
    if (
        state == "Running"
        and current_revision == binding["revision"]
        and tip == binding["candidate"]
    ):
        assert request["proposal"] == proposed
        assert agents.ask.await_args.args == ("assess_failure_question",)
    else:
        assert request["proposal"] is None
        agents.ask.assert_not_awaited()


@pytest.mark.parametrize("native", [True, False], ids=["file-reader", "access-reader"])
@pytest.mark.parametrize(
    "state,open_question,confirmed",
    [
        ("User Action Required", True, True),
        ("User Action Required", False, False),
        ("Ready", True, False),
    ],
)
def test_escalation_requires_independent_readback_of_an_open_question(
    tmp_path,
    monkeypatch,
    native,
    state,
    open_question,
    confirmed,
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.engine import Item

    item = Item("repair", str(tmp_path / "saved-work"), "work/repair")
    config = {"project": str(tmp_path), "state": str(tmp_path)}
    answer = {"status": "user_action_required", "detail": "Which release should ship?"}
    observed = {"state": state, "handoff_confirmed": open_question}
    if native:
        config["work_item_provider"] = {"recovery_command": ["file-reader"]}
    agents = Agents(config, Mock())
    agents.ask = AsyncMock(return_value=answer)
    agents.read_recovery = AsyncMock(return_value=observed)
    reader = AsyncMock()
    reader.count.return_value = observed
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: reader)
    call = agents.escalate(item, "Release target missing")
    if confirmed:
        assert asyncio.run(call) == answer
    else:
        with pytest.raises(ValueError, match="confirmed an open question"):
            asyncio.run(call)
    assert agents.ask.await_count == 1
    expected = {"next_status": "User Action Required", "work_item_update": None}
    if native:
        reader.count.assert_awaited_once_with(
            {"action": "observe_recovery", "item_id": "repair", "expected_proposal": expected},
            "observe_recovery",
            command=["file-reader"],
        )
        agents.read_recovery.assert_not_awaited()
    else:
        agents.read_recovery.assert_awaited_once_with("repair", expected=expected)


def test_unnamed_recovery_never_launches_a_backlog_wide_writer(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.ask = AsyncMock()
    with pytest.raises(ValueError, match="named work item"):
        asyncio.run(agents.unblock(epic=None, excluded=[]))
    agents.ask.assert_not_awaited()


@pytest.mark.parametrize(
    "result,expected",
    [
        ({"state": "Blocked", "detail": "Nothing changed"}, None),
        (
            {"state": "Ready", "confirmed_revision": "tracker-v1", "detail": "Verified"},
            "dispatch-v1",
        ),
        ({"state": "Ready", "confirmed_revision": "newer", "detail": "Verified"}, ""),
    ],
)
def test_ready_confirmation_is_bound_to_the_original_tracker_revision(result, expected):
    before = {"state": "Ready", "revision": "tracker-v1", "dispatch_revision": "dispatch-v1"}
    proposal = {"next_status": "Ready", "work_item_update": None}
    if expected is None:
        with pytest.raises(ValueError, match="did not confirm"):
            Agents.recovery_result(before, proposal, result)
    else:
        outcome = Agents.recovery_result(before, proposal, result)
        assert outcome.get("retry_ready_revision", "") == expected


@pytest.mark.parametrize("stored,fallback", [(False, False), (True, False), (True, True)])
def test_write_failure_on_unchanged_record_preserves_only_mandatory_decisions(
    tmp_path, stored, fallback
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    prior = {"state": "Blocked", "revision": "r1"}
    payload = {
        "observation": prior,
        "proposal": {"next_status": "User Action Required", "work_item_update": None},
        "decision_fallback": fallback,
    }
    store = DispatchReceipts(tmp_path) if stored else None
    if store:
        store.save_write("pilot", None, "failed attempt", "operation", payload)
    agents.ask = AsyncMock(side_effect=RuntimeError("Write refused"))
    agents.read_recovery = AsyncMock(return_value=prior)
    with pytest.raises(RuntimeError, match="Write refused"):
        asyncio.run(agents.publish_recovery("pilot", payload, store, "operation"))
    assert agents.read_recovery.await_count == int(stored)
    if store:
        assert bool(store.saved_write("pilot")) == fallback


def test_native_retry_replays_one_unchanged_pending_operation(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    state = {"state": "Blocked", "revision": "r1"}
    payload = {
        "file_writer": True,
        "observation": state,
        "proposal": {"next_status": "Queued", "work_item_update": None},
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", None, "blocked", "op", payload)
    reader = Mock(
        count=AsyncMock(side_effect=[state, {"state": "Waiting", "detail": "Dependency recorded"}])
    )
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: reader)
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path),
            "work_item_provider": {"type": "file", "recovery_command": ["writer"]},
        },
        Mock(),
    )
    agents.ask = AsyncMock()
    result = asyncio.run(
        agents.unblock(target="pilot", excluded=[], epic=None, recovery_store=store)
    )
    assert result["recovery_state"] == "Waiting" and store.saved_write("pilot") is None
    assert [call.args[0]["action"] for call in reader.count.await_args_list] == [
        "observe_recovery",
        "apply_recovery",
    ]
    agents.ask.assert_not_awaited()


def test_agent_count_uses_selected_scope_and_excludes_current_assignments(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"state": str(tmp_path), "project": str(tmp_path)}, Mock())
    agents.ask = AsyncMock(return_value={"blocked_count": 2})
    assert asyncio.run(agents.blocked_count(epic="release", excluded=["working"])) == 2
    call = agents.ask.await_args
    assert call.args == ("blocked_count",) and call.kwargs["epic"] == "release"
    assert call.kwargs["excluded"] == ["working"]


def test_direct_recovery_can_confirm_a_handoff_without_a_pending_operation(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents(
        {"project": str(tmp_path), "state": str(tmp_path), "evidence_dispatch": True}, Mock()
    )
    agents.ask = AsyncMock(
        return_value={"state": "Waiting", "stale": False, "detail": "Waiting for release"}
    )
    agents.read_recovery = AsyncMock(
        return_value={
            "state": "Waiting",
            "revision": "r2",
            "dispatch_revision": "v2",
            "handoff_confirmed": True,
        }
    )
    payload = {
        "observation": {"state": "Blocked", "revision": "r1"},
        "proposal": {"next_status": "Queued", "work_item_update": None},
    }
    outcome = asyncio.run(agents.publish_recovery("pilot", payload, None, "operation"))
    assert outcome["recovery_state"] == "Waiting" and "schedule_ready" not in outcome


def test_mandatory_decision_stays_pending_if_writer_claims_success_without_a_handoff(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    before = {"state": "Blocked", "revision": "original"}
    pending = {
        "observation": before,
        "proposal": {"next_status": "User Action Required", "work_item_update": None},
        "decision_fallback": True,
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", None, "failed repair", "op", pending)
    agents = Agents({"state": str(tmp_path), "project": str(tmp_path)}, Mock())
    agents.ask = AsyncMock(
        return_value={"state": "User Action Required", "detail": "Published", "stale": False}
    )
    agents.read_recovery = AsyncMock(return_value=before | {"handoff_confirmed": False})
    with pytest.raises(ValueError, match="did not confirm"):
        asyncio.run(agents.publish_recovery("pilot", pending, store, "op"))
    assert store.saved_write("pilot") == ("op", pending) and not store.ready_handoffs()


def test_file_write_failure_without_a_runner_operation_leaves_recovery_to_tracker(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"state": str(tmp_path), "project": str(tmp_path)}, Mock())
    tracker = Mock(count=AsyncMock(side_effect=OSError("File write interrupted")))
    payload = {
        "observation": {"state": "Blocked", "revision": "r1"},
        "proposal": {"next_status": "Ready", "work_item_update": None},
    }
    with pytest.raises(OSError, match="File write interrupted"):
        asyncio.run(agents.publish_file_recovery("pilot", payload, tracker, ["writer"]))
    assert (
        tracker.count.await_count == 1
        and tracker.count.await_args.args[0]["action"] == "apply_recovery"
    )


def test_superseding_user_decision_is_preserved_during_escalation(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"state": str(tmp_path), "project": str(tmp_path)}, Mock())
    newer = {"status": "superseded", "detail": "The user has already cancelled this item."}
    agents.ask = AsyncMock(return_value=newer)
    agents.read_recovery = AsyncMock()
    assert (
        asyncio.run(agents.escalate(Item("pilot", str(tmp_path), "work/pilot"), "Old failure"))
        == newer
    )
    agents.read_recovery.assert_not_awaited()
    agents.ask.assert_awaited_once()


@pytest.mark.parametrize("action", ["assess_recovery", "assess_decision"])
def test_read_only_assessment_leaves_tracker_available_for_admission(tmp_path, action):
    command = tmp_path / "role.py"
    command.write_text(
        "import json,os,time\nfrom pathlib import Path\n"
        "r=json.loads(Path(os.environ['HARNESS_REQUEST']).read_text())\n"
        "if r['action'] in ('assess_recovery','assess_decision'):\n"
        " Path('assessing').touch()\n"
        " while not Path('ready-selected').exists(): time.sleep(.01)\n"
        " result=({'next_status':'Ready','work_item_update':None} if r['action']=='assess_recovery' else "
        "{'action':'resume','decision_id':'d','revision':'r','reason':'Answered','next_action':'Resume'})\n"
        "else:\n"
        " assert r['action']=='ready' and 'a' in r['excluded']\n"
        " Path('ready-selected').touch()\n"
        " result={'items':[{'id':'b','branch':'work/b','worktree':str(Path.cwd()/'b')}]}\n"
        "Path(os.environ['HARNESS_RESULT']).write_text(json.dumps(result))\n"
    )
    agents = Agents(
        {
            "project": str(tmp_path),
            "state": str(tmp_path / "state"),
            "access": [sys.executable, str(command)],
            "access_timeout": 3,
        },
        lambda *_args, **_fields: None,
    )

    async def scenario():
        assessment = asyncio.create_task(agents.ask(action, target_item="a"))
        try:
            async with asyncio.timeout(2):
                while not (tmp_path / "assessing").exists():
                    await asyncio.sleep(0.01)
                items = await agents.ready(1, None, False, ["a"])
                assert items[0].id == "b"
                result = await assessment
                assert result.get("next_status", result.get("action")) in {"Ready", "resume"}
        finally:
            if not assessment.done():
                assessment.cancel()
                await asyncio.gather(assessment, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize(("action", "limit"), [("ready", 300), ("reconcile", 60)])
@pytest.mark.parametrize("lock_held", [False, True])
def test_named_file_transition_releases_writer_by_state_deadline(
    tmp_path, monkeypatch, action, limit, lock_held
):
    from contextlib import nullcontext

    from backlog_harness.provider_lock import provider_lock

    async def scenario():
        state = tmp_path / "state"
        events = []
        agents = Agents(
            {
                "project": str(tmp_path),
                "state": str(state),
                "access_timeout": 900,
                "work_item_provider": {"type": "file"},
                "access": [sys.executable, "-c", "import time; time.sleep(30)"],
            },
            lambda name, **fields: events.append((name, fields)),
        )
        clock = asyncio.timeout
        budgets = []

        def accelerated(seconds):
            budgets.append(seconds)
            return clock(0.15)

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "timeout", accelerated)
            async with provider_lock(state, "one") if lock_held else nullcontext():
                with pytest.raises(RuntimeError, match=action):
                    await agents.ask(action, target_item="one")
        assert budgets == [limit]
        phase = "waiting" if lock_held else "running"
        assert any(
            name == "provider_timeout" and fields["phase"] == phase for name, fields in events
        )
        assert any(name == "agent_group_stopped" for name, _ in events) == (not lock_held)
        assert agents.running_invocations() == []
        async with clock(0.5), provider_lock(state, "one"):
            pass

    asyncio.run(scenario())


def test_committed_question_requires_the_same_worker_item_and_candidate(tmp_path):
    invocation = "f" * 32
    folder = tmp_path / invocation
    folder.mkdir()
    (folder / "worker-exit").write_text("0")
    request = {
        "role": "development",
        "item": {"id": "repair", "branch": "work/repair"},
        "question_binding": {"main_base": "a" * 40, "worker_base": "b" * 40},
    }
    config = {
        "project": str(tmp_path),
        "state": str(tmp_path),
        "work_item_provider": {
            "type": "file",
            "command": [sys.executable],
            "recovery_command": [sys.executable],
        },
    }
    agents = Agents(config, lambda *_args, **_kw: None)
    assert agents.question_binding(Item("repair", str(tmp_path), "work/repair")) == {}

    def read(target="repair"):
        return asyncio.run(agents.committed_question(target, invocation))

    result = folder / "result.json"
    result.write_text(json.dumps({"status": "success"}))
    assert read() is None
    result.write_text(json.dumps({"status": "user_action_required", "detail": "unconfirmed"}))
    (folder / "request.json").write_text(json.dumps(request))
    assert read("different") is None and read() is None
    result.write_text(json.dumps({"status": "user_action_required", "detail": "c" * 40}))
    settings = config["work_item_provider"]
    settings["recovery_command"] = [
        sys.executable,
        "-c",
        "import sys; sys.exit('Unsupported recovery operation')",
    ]
    assert read() is None
    settings["recovery_command"] = [
        sys.executable,
        "-c",
        "import sys; sys.exit('Tracker unavailable')",
    ]
    assert read()["retry_question"]
    settings["recovery_command"] = [
        sys.executable,
        "-c",
        'print(\'{"publish_worker_question":{"state":"Ready","detail":"candidate changed","unverified":true}}\')',
    ]
    assert read() is None
    settings["recovery_command"] = [
        sys.executable,
        "-c",
        'print(\'{"publish_worker_question":{"state":"User Action Required","detail":"Question saved"}}\')',
    ]
    result = asyncio.run(agents.reconcile("repair", invocation))
    assert result == {
        "status": "success",
        "recovery_state": "User Action Required",
        "detail": "Question saved",
    }


@pytest.mark.parametrize("recovery_command", [None, ["legacy-provider"]])
def test_native_submission_reconciliation_requires_conditional_provider(tmp_path, recovery_command):
    from unittest.mock import AsyncMock, Mock

    config = {
        "project": str(tmp_path),
        "state": str(tmp_path),
        "work_item_provider": {
            "type": "file",
            "human_submission_command": ["submission-provider"],
            "recovery_command": recovery_command,
        },
    }
    agents = Agents(config, Mock())
    agents.committed_question = AsyncMock(return_value=None)
    agents.reconcile_file = AsyncMock(return_value=None)
    agents.ask = AsyncMock()

    with pytest.raises(RuntimeError, match="requires a current conditional recovery provider"):
        asyncio.run(agents.reconcile("child", "completed:parent"))

    if recovery_command:
        agents.reconcile_file.assert_awaited_once_with(
            "child", "completed:parent", recovery_command
        )
    else:
        agents.reconcile_file.assert_not_awaited()
    agents.ask.assert_not_awaited()


def test_native_submission_recovery_requires_conditional_provider(tmp_path):
    from unittest.mock import AsyncMock, Mock

    config = {
        "project": str(tmp_path),
        "work_item_provider": {
            "type": "file",
            "human_submission_command": ["submit"],
        },
    }
    agents = Agents(config, Mock())
    agents.ask = AsyncMock()

    with pytest.raises(
        RuntimeError, match="File recovery requires a conditional recovery provider"
    ):
        asyncio.run(agents.unblock(epic=None, excluded=[], target="item"))

    agents.ask.assert_not_awaited()


def test_exhausted_ready_preparation_keeps_the_decision_and_reports_the_failure(tmp_path):
    from unittest.mock import AsyncMock, Mock

    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.read_recovery = AsyncMock(
        return_value={
            "state": "Ready",
            "title": "Audit",
            "revision": "record",
            "dispatch_revision": "offer",
            "unfinished_prerequisites": [],
        }
    )
    agents.ask = AsyncMock()
    with pytest.raises(RuntimeError, match="checkout busy"):
        asyncio.run(
            agents.unblock(
                target="audit",
                epic=None,
                excluded=[],
                decision_due=lambda _: True,
                evidence="Preparation declined for Ready revision offer: checkout busy",
            )
        )
    evidence = "Preparation declined for Ready revision offer: checkout busy"
    retry = asyncio.run(
        agents.unblock(
            target="audit",
            epic=None,
            excluded=[],
            decision_due=lambda _: True,
            evidence=evidence,
            previous_assessment=(
                "Assignment preparation still needs repair for audit. " + evidence
            ),
        )
    )
    assert retry["retry_ready_revision"] == retry["schedule_ready"] == "offer"
    assert "checkout busy" in retry["detail"]
    agents.ask.assert_not_awaited()


def test_scoped_reconciliation_bounds_failed_assessments_across_restart(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.codex_circuit import CodexDeferred, CodexUsageLimit
    from backlog_harness.dispatch_receipts import DispatchReceipts

    tracker = AsyncMock()
    facts = {"state": "Ready", "unfinished": [], "diagnostics": []}
    snapshot = {"fingerprint": "one", "detail": None, "facts": facts}
    tracker.count.return_value = {
        "state": "Ready",
        "revision": "version",
        "reconciliation": snapshot,
    }
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda config: tracker)
    cfg = {"state": str(tmp_path)}

    async def scenario():
        for used in range(2):
            agents = Agents(cfg, lambda *args, **kwargs: None)
            for reason in (CodexDeferred, CodexUsageLimit):
                agents.ask = AsyncMock(side_effect=reason)
                with pytest.raises(reason):
                    await agents.reconcile_file("item", "checkpoint", ["provider"])
                watch = DispatchReceipts(tmp_path).reconciliation_watches()["item"]
                assert watch["attempts"] == used
            agents.ask = AsyncMock(side_effect=TimeoutError)
            with pytest.raises(TimeoutError):
                await agents.reconcile_file("item", "checkpoint", ["provider"])
            assert agents.ask.await_args.args == ("assess_reconciliation",)
        agents = Agents(cfg, lambda *args, **kwargs: None)
        agents.ask = AsyncMock()
        assert (
            "twice" in (await agents.reconcile_file("item", "checkpoint", ["provider"]))["detail"]
        )
        agents.ask.assert_not_awaited()
        snapshot["fingerprint"] = "two"
        agents.ask.return_value = {
            "next_status": "Keep",
            "work_item_update": {"instructions": "Resume the assigned owner."},
        }
        result = await agents.reconcile_file("item", "snapshot:new", ["provider"])
        assert result["detail"] == "Resume the assigned owner."
        agents.ask.assert_awaited_once()

    asyncio.run(scenario())


def test_reconciliation_resumes_after_write_before_receipt(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    store.watch_reconciliation(
        "child",
        {
            "fingerprint": "old",
            "evidence": "checkpoint",
            "attempts": 1,
            "generation": "first",
            "hold": False,
            "proposal": {"next_status": "Queued", "work_item_update": None},
        },
    )
    tracker = AsyncMock()
    tracker.count.return_value = {
        "state": "Waiting",
        "revision": "new",
        "handoff_confirmed": True,
        "reconciliation": {
            "fingerprint": "new",
            "detail": "Waiting for parent",
            "facts": {"state": "Waiting"},
        },
    }
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: tracker)
    agents = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    agents.ask = AsyncMock()
    result = asyncio.run(agents.reconcile_file("child", "checkpoint", ["provider"]))
    assert "Confirmed the published Waiting" in result["detail"]
    assert [call.args[1] for call in tracker.count.await_args_list] == ["observe_recovery"] * 2
    agents.ask.assert_not_awaited()


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize(
    ("confirmed", "revision"), [(True, "old"), (True, "new"), (False, "new"), (None, "old")]
)
def test_answer_publication_retains_original_binding_and_never_uses_unbound_fallback(
    tmp_path, resumed, confirmed, revision
):
    from unittest.mock import AsyncMock, Mock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    answer = {"decision_id": "original", "checkpoint": "saved"}
    proposal = {"next_status": "Ready", "work_item_update": None}
    payload = {
        "observation": {
            "state": "Ready",
            "revision": "old",
            "dispatch_revision": "admit",
            "answered_assignment": answer,
        },
        "proposal": proposal,
    }
    store = DispatchReceipts(tmp_path)
    store.save_write("pilot", None, "blocker", "operation", payload)
    agents = Agents({"project": str(tmp_path), "state": str(tmp_path)}, Mock())
    agents.read_recovery = AsyncMock()
    current = {
        "state": "Ready",
        "revision": revision,
        "dispatch_revision": "admit",
        "handoff_confirmed": confirmed,
    }
    tracker = Mock(
        count=AsyncMock(side_effect=[current] if resumed else [{"state": "Ready"}, current])
    )
    operation = agents.publish_file_recovery(
        "pilot", payload, tracker, ["writer"], store, "operation", resumed
    )
    accepted = confirmed is True and revision == "old"
    if accepted:
        assert asyncio.run(operation)["status"] == "success"
    else:
        with pytest.raises(ValueError, match="bound assignment answer"):
            asyncio.run(operation)
        assert store.pending_writes() == [("unblock", "pilot", "blocker")]
    agents.read_recovery.assert_not_awaited()
    assert tracker.count.await_args.args[0]["expected_answer"] == answer
    assert store.ready_handoffs() == ([("pilot", "admit", None)] if accepted else [])


@pytest.mark.parametrize(
    "confirmation",
    [
        "missing",
        None,
        [],
        {"unexpected": True},
        {},
        {"expected_answer": {"decision_id": "original"}},
    ],
)
def test_reconciliation_retry_retains_confirmation_or_holds_ambiguous_legacy_watch(
    tmp_path, monkeypatch, confirmation
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    watch = {
        "fingerprint": "old",
        "evidence": "checkpoint",
        "attempts": 1,
        "generation": "first",
        "hold": False,
        "primary_revision": "new",
        "proposal": {"next_status": "Ready", "work_item_update": None},
    }
    if confirmation != "missing":
        watch["confirmation"] = confirmation
    store.watch_reconciliation("child", watch)
    tracker = AsyncMock()
    tracker.count.return_value = {
        "state": "Ready",
        "revision": "new",
        "handoff_confirmed": True,
        "reconciliation": {"fingerprint": "new", "detail": "", "facts": {"state": "Ready"}},
    }
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: tracker)
    agents = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    agents.ask = AsyncMock()
    outcome = asyncio.run(agents.reconcile_file("child", "checkpoint", ["provider"]))
    valid = isinstance(confirmation, dict) and set(confirmation) in (set(), {"expected_answer"})
    if valid:
        assert "Confirmed the published Ready" in outcome["detail"]
        assert tracker.count.await_args.args[0] == {
            "action": "observe_recovery",
            "item_id": "child",
            "reconciliation": {"evidence": "checkpoint"},
            "expected_proposal": watch["proposal"],
            **confirmation,
        }
    else:
        assert "no retained confirmation binding" in outcome["detail"]
        assert tracker.count.await_count == 1
        assert store.reconciliation_watches()["child"]["hold"]
    agents.ask.assert_not_awaited()


@pytest.mark.parametrize("confirmed", [False, None])
def test_reconciliation_failed_bound_retry_stays_held_across_changed_observations(
    tmp_path, monkeypatch, confirmed
):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    confirmation = {"expected_answer": {"decision_id": "original", "checkpoint": "saved"}}
    proposal = {"next_status": "Ready", "work_item_update": None}
    store.watch_reconciliation(
        "child",
        {
            "fingerprint": "old",
            "evidence": "checkpoint",
            "attempts": 1,
            "generation": "first",
            "hold": False,
            "proposal": proposal,
            "confirmation": confirmation,
        },
    )
    tracker = AsyncMock()
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: tracker)
    agents = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    agents.ask = AsyncMock(return_value=proposal)
    for fingerprint in ("new", "changed-again"):
        tracker.count.reset_mock()
        tracker.count.return_value = {
            "state": "Ready",
            "revision": fingerprint,
            "handoff_confirmed": confirmed,
            "reconciliation": {
                "fingerprint": fingerprint,
                "detail": "",
                "facts": {"state": "Ready"},
            },
        }
        outcome = asyncio.run(agents.reconcile_file("child", "checkpoint", ["provider"]))
        assert "retained binding" in outcome["detail"]
        assert tracker.count.await_count == 2
        assert (
            tracker.count.await_args.args[0]["expected_answer"] == confirmation["expected_answer"]
        )
        saved = store.reconciliation_watches()["child"]
        assert (
            saved["hold"]
            and saved["confirmation"] == confirmation
            and saved["proposal"] == proposal
        )
        agents.ask.assert_not_awaited()


def test_reconciliation_saves_answer_binding_before_publication(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    answer = {"decision_id": "original", "checkpoint": "saved"}
    proposal = {"next_status": "Ready", "work_item_update": None}
    snapshot = {
        "fingerprint": "old",
        "detail": "",
        "facts": {"state": "Ready", "unfinished": [], "diagnostics": []},
    }

    async def count(request, action, **kwargs):
        if action == "apply_recovery":
            assert store.reconciliation_watches()["child"]["confirmation"] == {
                "expected_answer": answer
            }
            assert request["answered_assignment"] == answer
            return {"state": "Ready", "detail": "Copied"}
        if "expected_proposal" in request:
            assert request["expected_answer"] == answer
            return {
                "state": "Ready",
                "revision": "old",
                "handoff_confirmed": True,
                "reconciliation": {**snapshot, "fingerprint": "new"},
            }
        return {
            "state": "Ready",
            "revision": "old",
            "answered_assignment": answer,
            "reconciliation": snapshot,
        }

    tracker = AsyncMock()
    tracker.count.side_effect = count
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: tracker)
    agents = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    agents.ask = AsyncMock(return_value=proposal)
    assert (
        asyncio.run(agents.reconcile_file("child", "checkpoint", ["provider"]))["status"]
        == "success"
    )


@pytest.mark.parametrize("scenario", ["interrupted", "pre-journal", "conflict", "changed-primary"])
def test_reconciliation_restarts_with_saved_answer(tmp_path, monkeypatch, scenario):
    from unittest.mock import AsyncMock

    from backlog_harness.dispatch_receipts import DispatchReceipts

    store = DispatchReceipts(tmp_path)
    answer = {"decision_id": "original", "checkpoint": "saved"}
    proposal = {"next_status": "Ready", "work_item_update": None}
    snapshot = {"fingerprint": "old", "detail": "", "facts": {"state": "Ready"}}
    watch = {
        "evidence": "original",
        "fingerprint": "old",
        "attempts": 1,
        "hold": True,
        "generation": "saved",
        "proposal": proposal,
        "confirmation": {"expected_answer": answer},
        "primary_revision": "saved-primary",
    }
    store.watch_reconciliation("child", watch)
    replayed = False
    can_replay = scenario in {"pre-journal", "interrupted"}
    revision = "changed-primary" if scenario == "changed-primary" else "saved-primary"

    async def count(request, action, **kwargs):
        nonlocal replayed
        if action == "apply_recovery":
            assert can_replay
            expected = {"action": "apply_recovery", "item_id": "child", "revision": "saved-primary"}
            if scenario == "interrupted":
                expected["resume_worker_answer"] = answer
            else:
                expected.update(
                    reconciliation={"evidence": "original", "fingerprint": "old"},
                    proposal=proposal,
                    answered_assignment=answer,
                )
            assert request == expected
            replayed = True
            return {"state": "Ready"}
        observation = {"state": "Ready", "revision": revision, "reconciliation": snapshot}
        if "expected_proposal" in request:
            assert request["expected_proposal"] == proposal
            assert request["expected_answer"] == answer
            return {**observation, "handoff_confirmed": replayed or scenario == "changed-primary"}
        assert request["reconciliation"] == {"evidence": "original"}
        return {
            **observation,
            "interrupted_answer_copy": scenario == "interrupted",
            "answer_copy_conflict": scenario == "conflict",
            "answered_assignment": None if scenario == "conflict" else answer,
        }

    tracker = AsyncMock()
    tracker.count.side_effect = count
    monkeypatch.setattr("backlog_harness.process.configured_provider", lambda cfg: tracker)
    agents = Agents({"state": str(tmp_path)}, lambda *args, **kwargs: None)
    agents.ask = AsyncMock()

    outcome = asyncio.run(agents.reconcile_file("child", "snapshot:saved:old", ["provider"]))

    assert replayed is can_replay
    assert tracker.count.await_count == (4 if can_replay else 2)
    agents.ask.assert_not_awaited()
    saved = store.reconciliation_watches()["child"]
    assert saved["hold"] is not can_replay
    if not can_replay:
        assert saved["confirmation"] == watch["confirmation"]
        assert saved["primary_revision"] == "saved-primary"
        assert "retained binding" in outcome["detail"]
    else:
        assert outcome["detail"] == "Confirmed the published Ready handoff for child."


@pytest.mark.parametrize("changed", [False, True])
def test_assignment_retry_admits_after_concrete_launch_preparation(tmp_path, changed):
    import threading

    async def scenario():
        prepared = threading.Event()
        continue_preparation = threading.Event()
        starts = []
        tracker_revision = "recorded"
        packet = {"revision": tracker_revision, "candidate": "a" * 40}
        item = Item("one", str(tmp_path), "work-item/one")
        agents = Agents({"project": str(tmp_path)}, lambda *_args, **_fields: None)

        def question_binding(assignment):
            assert assignment == item
            prepared.set()
            assert continue_preparation.wait(timeout=5)
            return {}

        async def admit():
            return tracker_revision == packet["revision"]

        async def start_worker(role, payload, cwd):
            starts.append((role, payload, cwd))
            return object()

        agents.question_binding = question_binding
        agents.start = start_worker
        launch = asyncio.create_task(agents.deliver(item, False, retry_admission=(packet, admit)))
        assert await asyncio.to_thread(prepared.wait, 5)
        if changed:
            tracker_revision = "superseding"
        continue_preparation.set()
        worker = await launch
        if changed:
            assert worker is None and not starts
        else:
            assert worker is not None
            assert starts[0][1]["assignment_retry"] == packet

    asyncio.run(scenario())


def test_compact_assignment_uses_scoped_admission_once(tmp_path):
    from pathlib import Path
    from unittest.mock import AsyncMock

    from backlog_harness.adapter import instructions_for

    async def scenario():
        agents = Agents(
            {
                "state": str(tmp_path),
                "project": str(tmp_path),
                "compact_development": True,
                "evidence_dispatch": True,
            },
            lambda *a: None,
        )
        item = Item("one", str(tmp_path), "work/one")
        agents.ask = AsyncMock(
            return_value={"items": [item.__dict__], "detail": "No unresolved dependency."}
        )
        agents.start = AsyncMock()
        await agents.ready(1, None, False, [], target=item.id)
        await agents.deliver(item, False)
        payload = agents.start.await_args.args[1]
        assert payload["access_assessment"] == "No unresolved dependency."
        assert "development-outcomes.md" in payload["instruction"]
        assert "Resolve dependency identities across queues" not in payload["instruction"]
        assert "parallel verb phrases" not in instructions_for({"role": "development", **payload})
        guide = Path(__file__).resolve().parents[1] / "src/backlog_harness/development-outcomes.md"
        assert str(guide) in payload["instruction"]
        assert "40-character candidate commit" in guide.read_text()
        await agents.deliver(item, True)
        resumed = agents.start.await_args.args[1]
        assert "access_assessment" not in resumed
        assert "compact_development" not in resumed
        assert "previously started but interrupted" in resumed["instruction"]
        assert "parallel verb phrases" in instructions_for({"role": "development", **resumed})
        for wording in ("each outcome.evidence must be one literal", "Use empty lists"):
            assert wording in guide.read_text()
            assert wording in resumed["instruction"]

    asyncio.run(scenario())


@pytest.mark.parametrize("evidence", ["a" * 32, "accepted delivery", "../outside"])
def test_merge_handoff_locates_saved_execution_without_treating_provider_evidence_as_path(
    tmp_path, evidence
):
    from unittest.mock import AsyncMock

    state = tmp_path / "state"
    folder = state / ("a" * 32)
    folder.mkdir(parents=True)
    (folder / "request.json").write_text('{"role":"development"}')
    (folder / "result.json").write_text('{"status":"success"}')
    agents = Agents({"project": str(tmp_path), "state": str(state)}, lambda *_a, **_k: None)
    agents.start = AsyncMock()
    asyncio.run(agents.integrate(target="one", evidence=evidence))
    role, payload = agents.start.call_args.args
    assert role == "merge"
    assert payload["evidence"] == evidence
    assert payload["runtime_evidence"]["state_directory"] == str(state.resolve())
    if evidence == "a" * 32:
        assert payload["runtime_evidence"]["invocation_files"] == {
            name: str((folder / name).resolve()) for name in ("request.json", "result.json")
        }
    else:
        assert "invocation_files" not in payload["runtime_evidence"]
    assert "verify the saved request identifies this item" in payload["instruction"]
