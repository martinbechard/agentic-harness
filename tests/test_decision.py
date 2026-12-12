"""Decision CLI against a separate synthetic provider; never the real backlog."""

import hashlib
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from backlog_harness.provider_lock import (
    coordinator,
)


@pytest.mark.parametrize(
    "kind,action",
    [
        ("answer", "resume"),
        ("answer", "hold"),
        ("allow", "needs_answer"),
        ("cancel", "cancel"),
        ("retry_blocked", "resume"),
    ],
)
def test_saved_decision_assessment_is_readonly_and_identity_bound(kind, action):
    import asyncio
    from unittest.mock import AsyncMock

    from backlog_harness.decision import ASSESS_INSTRUCTION, assess_saved

    evidence = {
        "request": {
            "decision_id": "d" * 64,
            "workspace": "/workspace",
            "decision": {"kind": kind, "answer": "  exact\nanswer  "},
        },
        "revision": "r" * 64,
        "source": "Complete pending question and conditions.",
    }
    result = {
        "decision_id": "d" * 64,
        "revision": "r" * 64,
        "action": action,
        "reason": "The user selected this option.",
        "next_action": "Resume preserved work.",
    }
    agents = type("Agents", (), {"ask": AsyncMock(return_value=result)})()
    assert asyncio.run(assess_saved(agents, evidence)) == result
    agents.ask.assert_awaited_once_with(
        "assess_decision", evidence=evidence, instruction=ASSESS_INSTRUCTION, cwd="/workspace"
    )
    assert "read-only" in ASSESS_INSTRUCTION and "not consent" in ASSESS_INSTRUCTION
    agents.ask.return_value = {**result, "revision": "newer"}
    with pytest.raises(ValueError, match="does not match"):
        asyncio.run(assess_saved(agents, evidence))
    agents.ask.return_value = {**result, "action": "delete_everything"}
    with pytest.raises(ValueError, match="exceeds"):
        asyncio.run(assess_saved(agents, evidence))


FIXTURE = Path(__file__).parent / "fixtures/decision_provider.py"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    record_path = root / "backlog/item.json"
    record_path.parent.mkdir()
    record = {
        "id": "one",
        "status": "User Action Required",
        "question": "Approve exact candidate abc123?",
        "candidate": "abc123",
        "kind": "approval",
        "options": [],
        "free_text": False,
        "history": ["original delivery"],
        "decisions": [],
    }
    record_path.write_text(json.dumps(record, indent=2))
    (root / "authority.json").write_text(json.dumps({"workspace": str(root)}))
    (root / "candidate.txt").write_text("preserve candidate")
    (root / "unrelated.txt").write_text("preserve unrelated edits")
    config = {
        "project": str(root),
        "state": str(tmp_path / "state"),
        **{r: [sys.executable, str(FIXTURE.resolve())] for r in ("access", "development", "merge")},
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    request = {
        "project": str(root),
        "item_id": "one",
        "workspace": str(root),
        "observed": {
            "locator": "backlog/item.json",
            "revision": revision(record_path),
            "question": record["question"],
            "candidate": record["candidate"],
        },
        "decision": {"kind": "allow", "answer": None},
    }
    (root / "observations.json").write_text(json.dumps({request["observed"]["revision"]: record}))
    return config, config_path, request, record_path


def revision(path):
    return hashlib.sha256(b"backlog/item.json\0" + path.read_bytes()).hexdigest()


def invoke(config_path, request, suffix=""):
    path = config_path.parent / f"decision{suffix}.json"
    path.write_text(json.dumps(request))
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "backlog_harness",
            "--config",
            str(config_path),
            "--decision",
            str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(process):
    stdout, stderr = process.communicate(timeout=15)
    results = [
        json.loads(line)
        for line in stdout.splitlines()
        if json.loads(line)["event"] == "decision_result"
    ]
    assert len(results) == 1, (stdout, stderr)
    return process.returncode, results[0]


@pytest.mark.parametrize(
    "kind,answer",
    [("allow", None), ("cancel", None), ("answer", "choice B"), ("answer", "custom answer")],
)
@pytest.mark.parametrize("online", [True, False])
def test_cli_persists_exact_decision_once_and_preserves_work(project, kind, answer, online):
    config, config_path, request, record_path = project
    if kind == "answer":
        record = json.loads(record_path.read_text())
        record.update(
            kind="choice", options=["choice A", "choice B"], free_text=answer == "custom answer"
        )
        record_path.write_text(json.dumps(record))
        request["observed"]["revision"] = revision(record_path)
    request["decision"] = {"kind": kind, "answer": answer}
    with coordinator(config) if online else nullcontext():
        code, first = finish(invoke(config_path, request))
        assert code == 0 and first["status"] == "applied" and first["persisted"] is True
        before = record_path.read_bytes()
        code, replay = finish(invoke(config_path, request))
        assert code == 0 and replay["status"] == "already_applied"
        assert replay["decision_id"] == first["decision_id"]
        assert record_path.read_bytes() == before
    record = json.loads(record_path.read_text())
    assert len(record["decisions"]) == 1 and record["history"] == ["original delivery"]
    assert record["candidate"] == "abc123"
    assert first["revision"] == revision(record_path)
    assert first["state"] == record["status"] == ("Cancelled" if kind == "cancel" else "Ready")
    assert record["decisions"][0]["submission"]["decision"] == request["decision"]
    for name in ("candidate.txt", "unrelated.txt"):
        assert (Path(config["project"]) / name).read_text().startswith("preserve")


@pytest.mark.parametrize(
    "mismatch",
    ["revision", "question", "candidate", "item_id", "choice", "invalid_answer", "published"],
)
def test_stale_or_ambiguous_decisions_refused_without_writes(project, mismatch):
    config, config_path, request, path = project
    if mismatch in ("revision", "question", "candidate"):
        request["observed"][mismatch] = "different"
    elif mismatch == "item_id":
        request["item_id"] = "different"
    elif mismatch == "published":
        (Path(config["project"]) / "authority.json").write_text(
            json.dumps({"workspace": "/another/current/source"})
        )
    else:
        record = json.loads(path.read_text())
        record.update(kind="choice", options=["A", "B"])
        path.write_text(json.dumps(record))
        request["observed"]["revision"] = revision(path)
        if mismatch == "invalid_answer":
            request["decision"] = {"kind": "answer", "answer": "C"}
    before = path.read_bytes()
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == 3 and result["status"] == "rejected" and result["persisted"] is False
    assert path.read_bytes() == before


def test_current_worktree_handoff_and_duplicate_concurrent_clicks(project):
    config, config_path, request, path = project
    workspace = Path(config["project"]) / ".worktrees/item"
    target = workspace / request["observed"]["locator"]
    target.parent.mkdir(parents=True)
    target.write_bytes(path.read_bytes())
    request["workspace"] = str(workspace)
    (Path(config["project"]) / "authority.json").write_text(
        json.dumps({"workspace": str(workspace)})
    )
    (Path(config["project"]) / "behavior").write_text("slow")
    before = path.read_bytes()
    with coordinator(config):
        one = invoke(config_path, request, "one")
        two = invoke(config_path, request, "two")
        first, second = finish(one), finish(two)
    assert first[0] == second[0] == 0
    assert {first[1]["status"], second[1]["status"]} == {"applied", "already_applied"}
    assert len(json.loads(target.read_text())["decisions"]) == 1
    assert path.read_bytes() == before


def test_lost_acknowledgement_is_unknown_and_retry_does_not_duplicate(project):
    config, config_path, request, path = project
    behavior = Path(config["project"]) / "behavior"
    behavior.write_text("lost_result")
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
        assert code == 1 and result["status"] == "unknown" and result["persisted"] is None
        assert len(json.loads(path.read_text())["decisions"]) == 1
        behavior.unlink()
        code, result = finish(invoke(config_path, request))
        assert code == 0 and result["status"] == "already_applied"
        assert len(json.loads(path.read_text())["decisions"]) == 1


@pytest.mark.parametrize("stopped_before", [False, True])
def test_standalone_decision_persists_and_retries_without_scheduler(project, stopped_before):
    config, config_path, request, path = project
    if stopped_before:
        with coordinator(config):
            pass
    # Decisions must not initialize or depend on scheduler state.
    scheduling = Path(config["state"]) / "control" / "scheduling.json"
    scheduling.parent.mkdir(parents=True, exist_ok=True)
    scheduling.write_text("invalid unrelated scheduling state")
    code, result = finish(invoke(config_path, request))
    assert code == 0 and result["persisted"] is True
    before = path.read_bytes()
    code, replay = finish(invoke(config_path, request))
    assert code == 0 and replay["status"] == "already_applied"
    assert path.read_bytes() == before
    assert scheduling.read_text() == "invalid unrelated scheduling state"


def test_result_identity_mismatch_is_never_reported_as_persisted(project):
    config, config_path, request, _ = project
    (Path(config["project"]) / "behavior").write_text("misbound")
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == 1 and result["persisted"] is None and result["status"] == "unknown"


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"extra": True},
        {"project": 3},
        {"project": "relative"},
        {"project": "/different"},
        {"workspace": "/nonexistent"},
        {"item_id": " "},
        {"observed": []},
        {"observed": {"locator": "", "revision": "r", "question": "q", "candidate": None}},
        {"observed": {"locator": "p", "revision": "r", "question": "q", "candidate": False}},
        {"decision": []},
        {"decision": {"kind": "other", "answer": None}},
        {"decision": {"kind": "answer", "answer": " "}},
        {"decision": {"kind": "allow", "answer": "option A"}},
    ],
)
def test_invalid_submission_fails_before_provider(project, change):
    from backlog_harness.decision import prepare

    config, config_path, request, _ = project
    request = None if change is None else {**request, **change}
    path = config_path.parent / "invalid.json"
    path.write_text(json.dumps(request))
    with pytest.raises(ValueError):
        prepare(path, config)


@pytest.mark.parametrize(
    "change",
    [
        {"extra": True},
        {"state": None},
        {"decision_id": "wrong"},
        {"item_id": "wrong"},
        {"status": "queued"},
        {"persisted": False},
        {"resolution": "cancelled"},
        {"revision": ""},
    ],
)
def test_provider_acknowledgement_must_match_persisted_decision(project, change):
    from backlog_harness.decision import validate_result

    _, _, request, _ = project
    request["decision_id"] = "stable-id"
    result = {
        "status": "applied",
        "decision_id": "stable-id",
        "item_id": "one",
        "persisted": True,
        "resolution": "approved",
        "state": "Ready",
        "revision": "new",
        "workspace": request["workspace"],
        "locator": request["observed"]["locator"],
        "detail": "read back",
    }
    with pytest.raises(ValueError):
        validate_result({**result, **change}, request)


def test_decision_waits_for_ordinary_provider_operation(project):
    import asyncio

    from backlog_harness.process import Agents

    config, config_path, request, path = project
    root = Path(config["project"])

    async def scenario():
        agents = Agents(config, lambda *a, **kw: None)
        ordinary = asyncio.create_task(agents.ask("status", item={"id": "one"}))

        async def started():
            while not (root / "ordinary.started").exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(started(), 5)
        decision = invoke(config_path, request)
        try:
            await asyncio.sleep(0.15)
            assert decision.poll() is None
            assert json.loads(path.read_text())["decisions"] == []
        finally:
            (root / "ordinary.release").touch()
        assert await ordinary == {"status": "running"}
        code, result = await asyncio.to_thread(finish, decision)
        assert code == 0 and result["status"] == "applied"

    with coordinator(config):
        asyncio.run(scenario())


def test_waiting_provider_lock_can_be_cancelled_and_reused(tmp_path):
    import asyncio

    from backlog_harness.provider_lock import provider_lock

    async def scenario():
        async def acquire():
            async with provider_lock(tmp_path):
                return True

        async with provider_lock(tmp_path):
            waiting = asyncio.create_task(acquire())
            await asyncio.sleep(0.02)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert await asyncio.wait_for(acquire(), 1)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "owner", ["bad json", "[]", '{"version":0}', '{"version":1,"project":"/wrong"}']
)
def test_incompatible_coordination_owner_is_rejected(project, owner):
    import fcntl

    from backlog_harness.provider_lock import CoordinationUnavailable, require_coordinator

    config, _, _, _ = project
    path = Path(config["state"]) / "provider-coordination.lock"
    path.parent.mkdir()
    with path.open("w+") as stream:
        stream.write(owner)
        stream.flush()
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(CoordinationUnavailable):
            require_coordinator(config)


def test_stopped_lease_and_second_runner_are_rejected(project):
    from backlog_harness.provider_lock import CoordinationUnavailable, require_coordinator

    config, config_path, _, _ = project
    with coordinator(config):
        require_coordinator(config)
        with pytest.raises(CoordinationUnavailable), coordinator(config):
            pass
        result = subprocess.run(
            [sys.executable, "-m", "backlog_harness", "--config", str(config_path)],
            input="",
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert result.returncode == 2 and "Another coordinated runner" in result.stderr
    with pytest.raises(CoordinationUnavailable):
        require_coordinator(config)


def test_unrelated_scan_note_preserves_human_decision_and_latest_history(project):
    from backlog_harness.decision import prepare

    config, config_path, request, path = project
    request_file = config_path.parent / "saved.json"
    request_file.write_text(json.dumps(request))
    original_id = prepare(request_file, config)["decision_id"]
    record = json.loads(path.read_text())
    record["history"].append("Merge scan: no eligible candidate; no action taken")
    path.write_text(json.dumps(record))
    assert revision(path) != request["observed"]["revision"]
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
        assert code == 0 and result["status"] == "applied"
        assert result["decision_id"] == original_id
        assert finish(invoke(config_path, request))[1]["status"] == "already_applied"
    persisted = json.loads(path.read_text())
    assert persisted["history"] == record["history"]
    assert persisted["decisions"][0]["submission"]["observed"] == request["observed"]
    assert len(persisted["decisions"]) == 1
    assert persisted["candidate"] == request["observed"]["candidate"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("question", "Approve broader work?"),
        ("candidate", "different-candidate"),
        ("conditions", ["Also authorize deployment"]),
        ("options", ["new choice"]),
        ("status", "Ready"),
        ("kind", "choice"),
    ],
)
def test_decision_relevant_changes_still_refuse_original_approval(project, field, value):
    config, config_path, request, path = project
    record = json.loads(path.read_text())
    record[field] = value
    path.write_text(json.dumps(record))
    before = path.read_bytes()
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == 3 and result["persisted"] is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("safe", [True, False])
def test_claim_free_policy_uses_native_transaction_or_reports_actual_blocker(project, safe):
    config, config_path, request, path = project
    root = Path(config["project"])
    (root / "authority.json").write_text(
        json.dumps(
            {
                "workspace": str(root),
                "claim_mode": "disabled",
                "scheduling": "SOLO",
                "native_transactions": safe,
            }
        )
    )
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == (0 if safe else 3)
    assert result["persisted"] is safe
    assert len(json.loads(path.read_text())["decisions"]) == int(safe)


def test_latest_revision_is_revalidated_before_decision_write(project):
    config, config_path, request, path = project
    (Path(config["project"]) / "behavior").write_text("concurrent_change")
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == 3 and "conditional update" in result["detail"]
    record = json.loads(path.read_text())
    assert record["question"] == "Approve a different scope?"
    assert record["decisions"] == []


def test_decision_queue_timeout_emits_waiting_without_launch_or_mutation(project):
    import fcntl

    config, config_path, request, path = project
    config["decision_timeout"] = 0.1
    config_path.write_text(json.dumps(config))
    with coordinator(config), (Path(config["state"]) / "provider.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = invoke(config_path, request)
        # Observe progress while the process is still blocked on the lock.
        first = json.loads(process.stdout.readline())
        assert first["event"] == "provider_waiting"
        assert first["item"] == request["item_id"] and first["timeout_seconds"] == 0.1
        code, result = finish(process)
    assert code == 3 and result["persisted"] is False
    assert result["decision_id"] == first["decision_id"]
    assert "waiting" in result["detail"]
    assert not list(Path(config["state"]).glob("*/request.json"))
    assert json.loads(path.read_text())["decisions"] == []


def test_decision_running_deadline_reports_unknown_preserves_id_and_reaps_agent(project):
    import os

    config, config_path, request, path = project
    config["decision_timeout"] = 0.5
    config_path.write_text(json.dumps(config))
    behavior = Path(config["project"]) / "behavior"
    behavior.write_text("sleep_after_write")
    with coordinator(config):
        process = invoke(config_path, request)
        output, error = process.communicate(timeout=10)
        assert process.returncode == 1, error
        events = [json.loads(line) for line in output.splitlines()]
        started = next(e for e in events if e["event"] == "provider_started")
        timeout = next(e for e in events if e["event"] == "provider_timeout")
        result = next(e for e in events if e["event"] == "decision_result")
        assert timeout["phase"] == "running"
        assert started["decision_id"] == result["decision_id"]
        assert result["status"] == "unknown" and result["persisted"] is None
        with pytest.raises(ProcessLookupError):
            os.kill(started["pid"], 0)
        assert len(json.loads(path.read_text())["decisions"]) == 1
        behavior.unlink()
        code, retry = finish(invoke(config_path, request))
        assert code == 0 and retry["status"] == "already_applied"
        assert retry["decision_id"] == result["decision_id"]


@pytest.mark.parametrize(
    "question,kind,options",
    [
        (
            "Authorize this verification, or keep that verification paused?",
            "approval",
            ["Authorize this verification", "Keep it paused"],
        ),
        (
            "Can you unlock the Mac running this session and tell me when it is unlocked?",
            "prerequisite_recheck",
            ["Unlock and confirm", "Keep the Mac locked for now"],
        ),
    ],
)
def test_allow_resumes_single_affirmative_path(project, question, kind, options):
    config, config_path, request, path = project
    record = json.loads(path.read_text())
    record.update(
        question=question,
        kind=kind,
        options=options,
        candidate=None,
    )
    path.write_text(json.dumps(record))
    request["observed"].update(revision=revision(path), question=record["question"], candidate=None)
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    assert code == 0 and result["resolution"] == "approved"
    assert json.loads(path.read_text())["decisions"][0]["submission"]["decision"] == {
        "kind": "allow",
        "answer": None,
    }


@pytest.mark.parametrize("kind", ["allow", "cancel"])
def test_historical_approval_is_reported_without_reapplying_or_reconciling_silently(project, kind):
    config, config_path, request, path = project
    record = json.loads(path.read_text())
    request["decision"]["kind"] = kind
    record["historical_resolution"] = {
        "question": record["question"],
        "candidate": record["candidate"],
        "resolution": "approved",
        "date": "2026-10-01",
    }
    path.write_text(json.dumps(record))
    request["observed"]["revision"] = revision(path)
    before = path.read_bytes()
    with coordinator(config):
        code, result = finish(invoke(config_path, request))
    if kind == "allow":
        assert code == 3 and result["status"] == "already_resolved"
        assert result["persisted"] is True and result["resolution"] == "approved"
        assert result["state"] == "User Action Required" and "reconciliation" in result["detail"]
        assert path.read_bytes() == before and record["decisions"] == []
    else:
        assert code == 0 and result["status"] == "applied"
        assert result["resolution"] == "cancelled" and result["state"] == "Cancelled"
        persisted = json.loads(path.read_text())
        assert persisted["historical_resolution"] == record["historical_resolution"]
        assert len(persisted["decisions"]) == 1


@pytest.mark.parametrize("resolution,detail", [("none", "evidence"), ("approved", "")])
def test_historical_result_requires_actual_resolution_and_evidence(project, resolution, detail):
    from backlog_harness.decision import validate_result

    _, _, request, _ = project
    request["decision_id"] = "stable-id"
    result = {
        "status": "already_resolved",
        "decision_id": "stable-id",
        "item_id": "one",
        "persisted": True,
        "resolution": resolution,
        "state": "User Action Required",
        "revision": "new",
        "workspace": request["workspace"],
        "locator": request["observed"]["locator"],
        "detail": detail,
    }
    with pytest.raises(ValueError, match="Historical resolution"):
        validate_result(result, request)


def test_prior_approval_cannot_be_acknowledged_as_item_cancellation(project):
    from backlog_harness.decision import validate_result

    _, _, request, _ = project
    request["decision_id"] = "stable-id"
    request["decision"]["kind"] = "cancel"
    result = {
        "status": "already_resolved",
        "decision_id": "stable-id",
        "item_id": "one",
        "persisted": True,
        "resolution": "approved",
        "state": "User Action Required",
        "revision": "new",
        "workspace": request["workspace"],
        "locator": request["observed"]["locator"],
        "detail": "Existing approval",
    }
    with pytest.raises(ValueError, match="does not cancel"):
        validate_result(result, request)


@pytest.mark.parametrize(
    "kind,still_blocked", [("answer", False), ("retry_blocked", False), ("retry_blocked", True)]
)
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("commit_failure", [False, True])
def test_published_answer_reaches_preserved_workspace_before_delivery(
    project, conflict, commit_failure, kind, still_blocked
):
    import asyncio

    from backlog_harness.decision import prepare, submit
    from backlog_harness.process import Agents

    config, _, request, path = project
    root = Path(config["project"])

    def git(where, *args):
        return subprocess.check_output(["git", "-C", str(where), *args], text=True).strip()

    record = json.loads(path.read_text())
    record.update(kind="choice", free_text=True, candidate=None)
    if kind == "retry_blocked":
        record["status"] = "Blocked"
    path.write_text(json.dumps(record))
    request["observed"].update(candidate=None, revision=revision(path))
    request["decision"] = {"kind": kind, "answer": "Adopt the harness as is"}
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Decision fixture")
    git(root, "add", "backlog/item.json")
    git(root, "commit", "-m", "Pending question")
    workspace = root.parent / "preserved"
    git(root, "worktree", "add", "-b", "item/one", str(workspace))
    (workspace / "candidate.txt").write_text("preserved candidate")
    git(workspace, "add", "candidate.txt")
    git(workspace, "commit", "-m", "Candidate before human answer")
    candidate = git(workspace, "rev-parse", "HEAD")
    local = json.loads((workspace / "backlog/item.json").read_text())
    local["history"].append("local delivery evidence")
    if conflict:
        local["question"] = "Different pending question"
    (workspace / "backlog/item.json").write_text(json.dumps(local))
    (workspace / "unrelated.txt").write_text("local unrelated edit")
    git(root, "add", "unrelated.txt")  # Must not sneak into the decision commit.
    (root / "authority.json").write_text(
        json.dumps({"workspace": str(root), "delivery_workspace": str(workspace)})
    )
    request_path = root.parent / "original.json"
    request_path.write_text(json.dumps(request))
    original_bytes = request_path.read_bytes()
    prepared = prepare(request_path, config)

    async def scenario():
        agents = Agents(config, lambda *a, **kw: None)
        hook = root / ".git/hooks/pre-commit"
        if commit_failure:
            hook.write_text("#!/bin/sh\nexit 1\n")
            hook.chmod(0o755)
        with coordinator(config):
            result = await submit(agents, prepared)
            if commit_failure:
                assert result["status"] == "unknown" and result["persisted"] is None
                assert json.loads(path.read_text())["decisions"][0]["submission"] == prepared
                assert json.loads(git(root, "show", "HEAD:backlog/item.json"))["decisions"] == []
                assert await agents.ready(1, None, False, []) == []
                hook.unlink()
                result = await submit(agents, prepared)
        assert result["status"] == ("already_applied" if commit_failure else "applied"), result
        published = json.loads(git(root, "show", "HEAD:backlog/item.json"))
        assert published["decisions"][0]["submission"] == prepared
        assert git(root, "diff", "--cached", "--name-only") == "unrelated.txt"
        # Simulate a provider restart: no in-memory workspace registry is available.
        agents = Agents(config, lambda *a, **kw: None)
        items = await agents.ready(1, None, False, [])
        if conflict:
            assert items == []
            assert not (workspace / "received-answer.json").exists()
            return
        assert items[0].worktree == str(workspace) and items[0].branch == "item/one"
        if still_blocked:
            (workspace / "still-blocked").touch()
        agent = await agents.deliver(items[0], False)
        assert (await agent.wait()).status == (
            "user_action_required" if still_blocked else "success"
        )
        received = json.loads((workspace / "received-answer.json").read_text())
        assert received["submission"]["decision_id"] == prepared["decision_id"]
        assert received["submission"]["decision"] == request["decision"]
        final = json.loads((workspace / "backlog/item.json").read_text())
        assert "local delivery evidence" in final["history"]
        assert "Running: retry received comment" in final["history"]
        if still_blocked:
            assert final["status"] == "Blocked"
            assert final["history"][-1] == "Blocked: blocker rechecked and remains"
        git(workspace, "merge-base", "--is-ancestor", candidate, "HEAD")
        assert (workspace / "unrelated.txt").read_text() == "local unrelated edit"

    asyncio.run(scenario())
    assert request_path.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "persisted,resolution,detail,valid",
    [
        (None, "none", "Written but commit failed", True),
        (False, "none", "Written but commit failed", False),
        (None, "answered", "Written but commit failed", False),
        (None, "none", "", False),
    ],
)
def test_provider_can_report_partial_publication(project, persisted, resolution, detail, valid):
    from backlog_harness.decision import validate_result

    _, _, request, _ = project
    request["decision_id"] = "original-id"
    result = {
        "status": "unknown",
        "decision_id": "original-id",
        "item_id": "one",
        "persisted": persisted,
        "resolution": resolution,
        "state": "Ready",
        "revision": "partial",
        "workspace": request["workspace"],
        "locator": request["observed"]["locator"],
        "detail": detail,
    }
    if valid:
        assert validate_result(result, request) == result
    else:
        with pytest.raises(ValueError, match="Unconfirmed publication"):
            validate_result(result, request)


@pytest.mark.parametrize("online", [True, False])
def test_blocked_comment_retry_persists_once_and_rejects_changed_blocker(project, online):
    config, config_path, request, path = project
    record = json.loads(path.read_text())
    record.update(status="Blocked", question="Service unavailable")
    path.write_text(json.dumps(record))
    request["observed"].update(revision=revision(path), question=record["question"])
    request["decision"] = {"kind": "retry_blocked", "answer": "Service restarted; please recheck"}
    with coordinator(config) if online else nullcontext():
        code, result = finish(invoke(config_path, request))
        assert code == 0 and result["resolution"] == "retry_requested"
        assert result["state"] == "Ready" and result["persisted"] is True
        saved = path.read_bytes()
        code, repeated = finish(invoke(config_path, request))
        assert code == 0 and repeated["status"] == "already_applied"
        assert path.read_bytes() == saved
        record = json.loads(saved)
        assert record["decisions"][0]["submission"]["decision"] == request["decision"]
        record.update(status="Blocked", question="Different blocker")
        path.write_text(json.dumps(record))
        before = path.read_bytes()
        request["decision"]["answer"] = "Another comment"
        code, rejected = finish(invoke(config_path, request))
        assert code == 3 and rejected["persisted"] is False
        assert path.read_bytes() == before


def test_historical_resolution_cannot_satisfy_new_blocked_retry(project):
    from backlog_harness.decision import validate_result

    _, _, request, _ = project
    request["decision_id"] = "new-retry"
    request["decision"] = {"kind": "retry_blocked", "answer": "Recheck the blocker"}
    result = {
        "status": "already_resolved",
        "decision_id": "new-retry",
        "item_id": "one",
        "persisted": True,
        "resolution": "approved",
        "state": "Ready",
        "revision": "old",
        "workspace": request["workspace"],
        "locator": request["observed"]["locator"],
        "detail": "An earlier approval exists",
    }
    with pytest.raises(ValueError, match="prior resolution cannot satisfy a new retry"):
        validate_result(result, request)


@pytest.mark.parametrize(
    "kind,payload,resolution,state",
    [
        ("accept_delivery", {}, "accepted", "Completed"),
        (
            "request_changes",
            {"requested_changes": "Rétablir les libellés"},
            "changes_requested",
            "Ready",
        ),
        (
            "request_changes",
            {"requested_changes": "Wait for prerequisites"},
            "changes_requested",
            "Waiting",
        ),
        (
            "request_changes",
            {"requested_changes": "Repair missing prerequisite"},
            "changes_requested",
            "Blocked",
        ),
        (
            "create_followup",
            {
                "title": "Improve labels",
                "type": "Feature",
                "requested_work": "Clarify the selected item",
            },
            "followup_created",
            "Completed",
        ),
    ],
)
def test_delivery_action_cli_uses_configured_provider_and_live_lease(
    project, kind, payload, resolution, state
):
    config, config_path, request, _ = project
    root = Path(config["project"])
    command = root / "delivery.py"
    command.write_text("""import json, sys
from pathlib import Path
raw = json.load(sys.stdin)
assert raw["action"] == "delivery_action"
s = raw["submission"]
result = {k:s[k] for k in ("decision_id","operation_id","protocol","workspace","item_id")}
result.update(status="applied", persisted=True, revision="new", locator="backlog/item", detail="Saved")
result.update(json.loads(Path("outcome.json").read_text()))
print(json.dumps({"delivery_action":result}))
""")
    config["work_item_provider"] = {
        "type": "file",
        "command": [sys.executable, "-V"],
        "delivery_action_command": [sys.executable, str(command)],
    }
    config_path.write_text(json.dumps(config))
    request.update(
        protocol="delivery-actions-v1",
        operation_id="f" * 32,
        observed={"locator": "backlog/item", "revision": "before", "delivery_id": "cycle"},
        decision={"kind": kind, "payload": payload},
    )
    child = (
        {"item_id": "two", "revision": "c", "locator": "backlog/two"}
        if kind == "create_followup"
        else None
    )
    (root / "outcome.json").write_text(
        json.dumps({"resolution": resolution, "state": state, "created_item": child})
    )
    probe = [
        sys.executable,
        "-m",
        "backlog_harness",
        "--config",
        str(config_path),
        "--decision-capabilities",
    ]

    def capabilities():
        return json.loads(subprocess.check_output(probe))

    assert capabilities()["live_coordinator_protocols"] == []
    assert capabilities()["standalone_protocols"] == ["delivery-actions-v1"]
    code, offline = finish(invoke(config_path, request))
    assert code == 0 and offline["persisted"] is True
    with coordinator({**config, "work_item_provider": {}}):
        assert capabilities()["live_coordinator_protocols"] == []
        assert finish(invoke(config_path, request))[1]["persisted"] is False
    with coordinator(config):
        assert capabilities()["live_coordinator_protocols"] == ["delivery-actions-v1"]
        code, result = finish(invoke(config_path, request))
        assert code == 0 and result["persisted"] and result["created_item"] == child
        canonical = json.dumps(request, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        assert result["decision_id"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if kind == "accept_delivery":
            for status in ("applied", "already_applied"):
                (root / "outcome.json").write_text(
                    json.dumps(
                        {
                            "status": status,
                            "resolution": resolution,
                            "state": "Accepted",
                            "created_item": None,
                        }
                    )
                )
                code, replay = finish(invoke(config_path, request))
                if status == "applied":
                    assert code == 1 and replay["status"] == "unknown"
                else:
                    assert code == 0 and replay["status"] == "already_applied"
        if kind == "request_changes":
            # A lost response may be retried after the corrected work has been delivered again.
            (root / "outcome.json").write_text(
                json.dumps(
                    {
                        "status": "already_applied",
                        "resolution": resolution,
                        "state": "Completed",
                        "created_item": None,
                    }
                )
            )
            code, replay = finish(invoke(config_path, request))
            assert code == 0 and replay["state"] == "Completed"
        (root / "outcome.json").write_text(
            json.dumps({"resolution": "approved", "state": "Ready", "created_item": None})
        )
        code, result = finish(invoke(config_path, request))
        assert code == 1 and result["status"] == "unknown" and result["persisted"] is None


def test_human_submission_capability_is_never_advertised_as_standalone(project):
    config, config_path, _, _ = project
    command = [sys.executable, str(FIXTURE.resolve())]
    config["work_item_provider"] = {
        "type": "file",
        "command": command,
        "delivery_action_command": command,
        "human_submission_command": command,
    }
    config_path.write_text(json.dumps(config))
    probe = [
        sys.executable,
        "-m",
        "backlog_harness",
        "--config",
        str(config_path),
        "--decision-capabilities",
    ]

    def capabilities():
        return json.loads(subprocess.check_output(probe))

    stopped = capabilities()
    assert stopped["supported_protocols"] == ["delivery-actions-v1", "human-submissions-v1"]
    assert stopped["standalone_protocols"] == ["delivery-actions-v1"]
    assert stopped["live_coordinator_protocols"] == []
    delivery_only = {
        **config,
        "work_item_provider": {
            "type": "file",
            "command": command,
            "delivery_action_command": command,
        },
    }
    with coordinator(delivery_only):
        live = capabilities()
    assert live["supported_protocols"] == ["delivery-actions-v1", "human-submissions-v1"]
    assert live["standalone_protocols"] == ["delivery-actions-v1"]
    assert live["live_coordinator_protocols"] == ["delivery-actions-v1"]


@pytest.mark.parametrize("reconcile_sdk", [False, True])
def test_saved_assessment_retry_uses_existing_execution(tmp_path, monkeypatch, reconcile_sdk):
    import asyncio

    from backlog_harness import human_submission

    request = {
        "protocol": "human-submissions-v1",
        "decision_id": "d" * 64,
        "item_id": "item",
        "workspace": str(tmp_path),
        "decision": {"kind": "answer", "answer": " exact answer "},
    }
    saved = {
        "protocol": request["protocol"],
        "decision_id": request["decision_id"],
        "item_id": request["item_id"],
        "workspace": request["workspace"],
        "persisted": True,
        "status": "saved",
        "resolution": "none",
        "state": "Ready",
        "revision": "revision",
        "locator": "backlog/item",
        "detail": "Saved",
        "processing": "pending_assessment",
    }
    processed = {
        **saved,
        "status": "applied",
        "resolution": "answered",
        "processing": "processed",
        "detail": "Applied",
    }
    evidence = {
        "protocol": request["protocol"],
        "request": request,
        "revision": "revision",
        "locator": "backlog/item",
        "state": "Ready",
        "source": "question",
    }
    proposal = {
        "decision_id": request["decision_id"],
        "revision": "revision",
        "action": "resume",
        "reason": "Answered",
        "next_action": "Continue",
    }
    calls = 0

    async def provider_operation(config, observed, phase, submitted=None):
        if phase in {"recover_save", "save"}:
            return saved
        if phase == "assessment":
            return evidence
        assert phase == "publish" and submitted == proposal
        return processed

    async def assess_saved(agents, observed, ownership):
        nonlocal calls
        calls += 1
        if calls == 1:
            invocation = "a" * 32
            runtime = Path(agents.config["state"]) / invocation
            runtime.mkdir(parents=True)
            payload = {"action": "assess_decision", "evidence": observed}
            (runtime / "request.json").write_text(json.dumps(payload))
            ownership[1](invocation, payload)
            if reconcile_sdk:
                (runtime / "sdk-execution.json").write_text("{}")
                raise RuntimeError("Result unavailable")
            (runtime / "backend-not-started").write_text("Spending authorization changed")
            raise RuntimeError("Spending authorization changed")
        return proposal

    monkeypatch.setattr(human_submission, "provider_operation", provider_operation)
    monkeypatch.setattr(human_submission, "assess_saved", assess_saved)
    from backlog_harness import codex

    command = ["codex", "--codex-bin", "/chosen/codex"]

    async def reconcile(runtime, invocation, cwd, *, access):
        assert cwd == request["workspace"]
        assert access == command
        return {"status": "completed", "result": proposal}

    monkeypatch.setattr(codex, "reconcile_assessment", reconcile)
    config = {"state": str(tmp_path / "state"), "project": str(tmp_path.parent), "access": command}
    agents = type("Agents", (), {"config": config})()
    folder = tmp_path / "job"
    first = asyncio.run(human_submission.process(agents, request, folder, require_saved=True))
    assert first["status"] == "saved" and first["processing"] == "failed"
    second = asyncio.run(human_submission.process(agents, request, folder, require_saved=True))
    if reconcile_sdk:
        assert second == processed and calls == 1
        return
    assert second == processed and calls == 2
    state = json.loads((folder / "submission-state.json").read_text())
    assert state["attempts"][0]["launch"] == "failed_before_start"
    assert state["attempts"][0]["launch_error"]["type"] == "SpendingDeferred"


def test_submission_journal_and_sdk_input_are_private(tmp_path):
    import os
    import stat

    from backlog_harness.human_submission import atomic_json, ownership

    folder = tmp_path / "human-submissions" / "job"
    folder.mkdir(parents=True, mode=0o755)
    previous = os.umask(0o022)
    try:
        with ownership(folder):
            assert stat.S_IMODE(folder.stat().st_mode) == 0o700
            for target in (folder / "submission-state.json", tmp_path / "sdk-execution.json"):
                target.write_text("{}")
                target.chmod(0o644)
                atomic_json(target, {"message": "test"})
                assert stat.S_IMODE(target.stat().st_mode) == 0o600
                with pytest.raises(TypeError):
                    atomic_json(target, {"message": object()})
                assert json.loads(target.read_text()) == {"message": "test"}
                assert not list(target.parent.glob("*.tmp"))
    finally:
        os.umask(previous)
