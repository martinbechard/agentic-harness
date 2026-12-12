"""Count-only admission checks never select, mutate, or start an agent themselves."""

import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest

from backlog_harness.work_item_provider import (
    FileWorkItemProvider,
    GitHubWorkItemProvider,
    configured_provider,
)


def count(provider, epic=None, outside=False, excluded=None):
    return asyncio.run(provider.ready_count(epic=epic, outside=outside, excluded=excluded or []))


def file_provider(tmp_path, source):
    script = tmp_path / "provider.py"
    script.write_text(source)
    return FileWorkItemProvider(
        str(tmp_path), ["backlog/features"], "status-field", [sys.executable, str(script)]
    )


def test_file_provider_calls_shared_eligibility_observer_with_exact_scope(tmp_path):
    provider = file_provider(
        tmp_path,
        "import json,sys\n"
        "from pathlib import Path\n"
        "request=json.load(sys.stdin)\n"
        "assert request == {'epic':'release','outside':True,'excluded':['one'],"
        "'paths':['backlog/features'],'layout':'status-field'}\n"
        "assert Path.cwd().name == " + repr(tmp_path.name) + "\n"
        "print(json.dumps({'ready_count':2}))\n",
    )
    assert count(provider, "release", True, ["one"]) == 2


@pytest.mark.parametrize(
    "output",
    [
        "invalid JSON",
        "[]",
        "{}",
        '{"ready_count":true}',
        '{"ready_count":-1}',
        '{"ready_count":1.5}',
        '{"ready_count":"1"}',
        '{"ready_count":1,"items":[]}',
    ],
)
def test_invalid_file_provider_response_is_not_a_count(tmp_path, output):
    provider = file_provider(tmp_path, "print(" + repr(output) + ")\n")
    with pytest.raises(ValueError):
        count(provider)


def test_file_provider_failure_is_not_empty_or_agent_fallback(tmp_path):
    provider = file_provider(
        tmp_path, "import sys\nprint('queue unavailable',file=sys.stderr)\nsys.exit(2)\n"
    )
    with pytest.raises(RuntimeError, match="queue unavailable"):
        count(provider)


def test_file_provider_timeout_reaps_process(tmp_path, monkeypatch):
    import os
    import signal

    provider = file_provider(tmp_path, "import time; time.sleep(60)\n")
    original = os.killpg
    stopped = []

    def stop(pid, sig):
        stopped.append((pid, sig))
        original(pid, sig)

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(provider.ready_count(epic=None, outside=False, excluded=[]), 0.1)
        assert stopped and stopped[0][1] == signal.SIGKILL
        with pytest.raises(ProcessLookupError):
            os.kill(stopped[0][0], 0)

    monkeypatch.setattr(os, "killpg", stop)
    asyncio.run(run())


@pytest.mark.parametrize(
    "settings",
    [
        [],
        {},
        {"type": []},
        {"type": "unknown"},
        {"type": "agent", "paths": []},
        {"type": "file"},
        {"type": "file", "command": []},
        {"type": "file", "command": "shell command"},
        {"type": "file", "command": [None]},
        {"type": "file", "timeout": 0},
        {"type": "file", "timeout": True},
        {"type": "file", "layout": "unknown"},
        {"type": "file", "paths": []},
        {"type": "file", "paths": "backlog"},
        {"type": "file", "paths": [""]},
        {"type": "github"},
        {"type": "github", "repository": "owner/repo;command"},
        {"type": "github", "repository": "owner/repo", "ready_label": ""},
        {"type": "github", "repository": "owner/repo", "ready_label": "a,b"},
        {"type": "github", "repository": "owner/repo", "ready_label": "Ready", "executable": ""},
    ],
)
def test_invalid_provider_configuration(tmp_path, settings):
    with pytest.raises(ValueError):
        configured_provider({"project": str(tmp_path), "work_item_provider": settings})


def test_explicit_optional_provider_configuration(tmp_path):
    config = {"project": str(tmp_path)}
    assert configured_provider(config) is None
    assert configured_provider({**config, "work_item_provider": {"type": "agent"}}) is None
    file = configured_provider(
        {**config, "work_item_provider": {"type": "file", "command": ["provider"]}}
    )
    assert file.paths == ["backlog/ready"]
    assert file.command == ["provider"]
    github = configured_provider(
        {
            **config,
            "work_item_provider": {
                "type": "github",
                "repository": "owner/repo",
                "ready_label": "Status: Ready",
            },
        }
    )
    assert github.repository == "owner/repo"
    assert github.executable == "gh"


class GitHubProcess:
    def __init__(self, output, code=0):
        self.returncode = code
        self.communicate = AsyncMock(return_value=(json.dumps(output).encode(), b"unavailable"))
        self.wait = AsyncMock()


@pytest.mark.parametrize(
    "epic,outside,excluded,expected",
    [
        (None, False, [], 3),
        ("Release", False, [], 1),
        ("Release", True, [], 2),
        (None, False, ["1", "#2", "owner/repo#3"], 0),
        (None, False, ["https://github.com/owner/repo/issues/1"], 2),
    ],
)
def test_github_all_pages_exclude_prs_and_scope(
    tmp_path, monkeypatch, epic, outside, excluded, expected
):
    process = GitHubProcess(
        [
            [
                {
                    "number": 1,
                    "milestone": {"title": "Release"},
                    "html_url": "https://github.com/owner/repo/issues/1",
                },
                {"number": 9, "pull_request": {}},
            ],
            [
                {"number": 2, "milestone": None},
                {"number": 3},
                {
                    "number": 1,
                    "milestone": {"title": "Release"},
                    "html_url": "https://github.com/owner/repo/issues/1",
                },
            ],
        ]
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    provider = GitHubWorkItemProvider(str(tmp_path), "owner/repo", "Status: Ready", "gh")
    assert count(provider, epic, outside, excluded) == expected
    args = spawn.call_args.args
    assert args == (
        "gh",
        "api",
        "repos/owner/repo/issues?state=open&labels=Status%3A+Ready&per_page=100",
        "--paginate",
        "--slurp",
    )
    process.wait.assert_awaited_once()


@pytest.mark.parametrize(
    "output,code,error",
    [
        ([], 1, RuntimeError),
        ({}, 0, ValueError),
        ([{}], 0, ValueError),
        ([[{}]], 0, ValueError),
        ([[{"number": True}]], 0, ValueError),
        ([[{"number": 1, "html_url": []}]], 0, ValueError),
        ([[{"number": 1, "milestone": "wrong"}]], 0, ValueError),
    ],
)
def test_github_errors_are_not_zero(tmp_path, monkeypatch, output, code, error):
    process = GitHubProcess(output, code)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(error):
        count(GitHubWorkItemProvider(str(tmp_path), "o/r", "ready", "gh"))
    process.wait.assert_awaited_once()


def test_github_timeout_reaps_real_process(tmp_path, monkeypatch):
    original = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        child = await original(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
        children.append(child)
        return child

    async def run():
        provider = GitHubWorkItemProvider(str(tmp_path), "o/r", "ready", "gh")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(provider.ready_count(epic=None, outside=False, excluded=[]), 0.1)
        assert children[0].returncode is not None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(run())


def test_configured_cli_skips_six_ineligible_records_then_observes_eligible_work(tmp_path):
    import signal

    import yaml

    from backlog_harness.cli import load_config

    # The real provider's eligibility resolver has its own tests. This fixture exposes
    # its observation, including the regression: six stored Ready records, none eligible.
    inventory = tmp_path / "inventory.json"
    records = [{"stored_state": "Ready", "eligible": False} for _ in range(6)]
    inventory.write_text(json.dumps(records))
    provider_script = tmp_path / "count.py"
    provider_script.write_text(
        "import json,sys\nfrom pathlib import Path\n"
        "request=json.load(sys.stdin)\n"
        "records=json.loads(Path('inventory.json').read_text())\n"
        "print(json.dumps({'ready_count':sum(r['eligible'] for r in records)}))\n"
    )
    script = tmp_path / "agent.py"
    script.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "r=json.loads(Path(os.environ['HARNESS_REQUEST']).read_text())\n"
        "assert r['work_item_provider']['type'] == 'file'\n"
        "out={'items': []} if r['role']=='access' else {'status': 'success'}\n"
        "Path(os.environ['HARNESS_RESULT']).write_text(json.dumps(out))\n"
    )
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "project": str(tmp_path),
                "state": str(tmp_path / "state"),
                **{
                    role: [sys.executable, str(script)]
                    for role in ("access", "development", "merge")
                },
                "thread_cleanup": {"enabled": False},
                "scheduling": {"poll_interval": 0.03, "merge_interval": 60},
                "work_item_provider": {
                    "type": "file",
                    "command": [sys.executable, str(provider_script)],
                },
            }
        )
    )
    assert load_config(path)["work_item_provider"]["type"] == "file"

    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "backlog_harness",
            "--config",
            str(path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        events = []

        async def collect():
            while line := await process.stdout.readline():
                events.append(json.loads(line))

        async def until(predicate):
            async with asyncio.timeout(10):
                while not predicate():
                    await asyncio.sleep(0.01)

        reader = asyncio.create_task(collect())
        try:
            await until(lambda: sum(e["event"] == "ready_count" for e in events) >= 2)
            assert not any(e.get("action") == "ready" for e in events)
            records[0]["eligible"] = True
            inventory.write_text(json.dumps(records))
            await until(lambda: any(e["event"] == "provider_response" for e in events))
            assert any(e["event"] == "ready_count" and e["count"] == 1 for e in events)
            assert any(e["event"] == "agent_started" and e["role"] == "access" for e in events)
            assert not any(e["event"] == "dispatched" for e in events)
            process.send_signal(signal.SIGINT)
            await asyncio.wait_for(process.wait(), 10)
            assert process.returncode == 0, (await process.stderr.read()).decode()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await reader

    asyncio.run(scenario())


def test_file_provider_reaps_group_when_parent_exits_with_child_holding_output(tmp_path):
    import subprocess

    provider = file_provider(
        tmp_path,
        "import subprocess,sys\nfrom pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "Path('child.pid').write_text(str(child.pid))\n"
        "print('{\"ready_count\":0}')\n",
    )

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(provider.ready_count(epic=None, outside=False, excluded=[]), 0.5)

    asyncio.run(run())
    child = (tmp_path / "child.pid").read_text()
    # A dead orphan can briefly remain as a zombie until the OS reaps it.
    status = subprocess.run(
        ["ps", "-p", child, "-o", "stat="], capture_output=True, text=True, check=False
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_file_blocked_count_uses_explicit_operation_and_blocked_scope(tmp_path):
    provider = file_provider(
        tmp_path,
        "import json,sys\n"
        "r=json.load(sys.stdin)\n"
        "assert r == {'action':'blocked_count','epic':'release','outside':False,"
        "'excluded':['one'],'paths':['backlog/features'],'layout':'status-field'}\n"
        "print(json.dumps({'blocked_count':3}))\n",
    )
    assert asyncio.run(provider.blocked_count(epic="release", excluded=["one"])) == 3
    folders = FileWorkItemProvider(str(tmp_path), ["backlog/ready"], "status-folders", ["x"])
    assert folders.blocked_paths == ["backlog/blocked"]


def test_old_ready_only_observer_cannot_masquerade_as_blocked_count(tmp_path):
    provider = file_provider(tmp_path, "print('{\"ready_count\":2}')")
    with pytest.raises(ValueError, match="blocked_count"):
        asyncio.run(provider.blocked_count(epic=None, excluded=[]))


def test_github_blocked_count_uses_explicit_label_and_existing_filters(tmp_path, monkeypatch):
    process = GitHubProcess(
        [
            [
                {"number": 1, "milestone": {"title": "release"}},
                {"number": 2, "pull_request": {}},
                {"number": 3, "milestone": {"title": "other"}},
            ]
        ]
    )
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    provider = GitHubWorkItemProvider(str(tmp_path), "owner/repo", "Ready", "gh", "Blocked")
    assert asyncio.run(provider.blocked_count(epic="release", excluded=[])) == 1
    assert "labels=Blocked" in launch.call_args.args[2]
    provider.blocked_label = None
    with pytest.raises(ValueError, match="blocked_label"):
        asyncio.run(provider.blocked_count(epic=None, excluded=[]))


@pytest.mark.parametrize(
    "kind,key,value",
    [
        ("file", "blocked_paths", []),
        ("file", "blocked_paths", ""),
        ("file", "blocked_paths", [1]),
        ("github", "blocked_label", ""),
        ("github", "blocked_label", "a,b"),
        ("github", "blocked_label", False),
    ],
)
def test_invalid_blocked_provider_settings(kind, key, value, tmp_path):
    settings = {"type": kind, key: value}
    if kind == "file":
        settings["command"] = ["provider"]
    else:
        settings.update(repository="owner/repo", ready_label="Ready")
    with pytest.raises(ValueError, match=key):
        configured_provider({"project": str(tmp_path), "work_item_provider": settings})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("observe_recovery", {"state": "Ready", "revision": "abc"}),
        ("observe_recovery", {"state": "Blocked", "revision": None}),
        ("apply_recovery", {"state": "Ready"}),
        ("apply_recovery", {"state": "Ready", "detail": "ok", "stale": "no"}),
    ],
)
def test_invalid_recovery_response_cannot_acknowledge_transition(tmp_path, field, value):
    response = json.dumps({field: value})
    provider = file_provider(tmp_path, "print(" + repr(response) + ")")
    with pytest.raises(ValueError):
        asyncio.run(provider.count({}, field))


@pytest.mark.parametrize(
    "observation",
    [
        None,
        {"state": "Ready", "revision": "x"},
        {"state": "Blocked", "revision": "x", "scheduling_issue": "cycle"},
        {"state": "Blocked", "revision": "x", "resumed": True},
        {"state": "Blocked", "revision": "x", "resumed": "false"},
        {"state": "Blocked", "revision": "x", "unfinished_prerequisites": "other"},
        {"state": "Blocked", "revision": "x", "unfinished_prerequisites": [" "]},
        {"state": "Holding", "revision": "x", "handoff_confirmed": 1},
        {"state": "Holding", "revision": "x", "in_scope": "false"},
        {"state": "Blocked", "revision": "x", "answered_assignment": {}},
        {"state": "Ready", "revision": "x", "dispatch_revision": "v", "answered_assignment": []},
        {"state": "Ready", "revision": "x", "dispatch_revision": "v", "answered_assignment": {}},
    ],
)
def test_file_tracker_rejects_ambiguous_recovery_observations(tmp_path, observation):
    response = json.dumps({"observe_recovery": observation})
    provider = file_provider(tmp_path, "print(" + repr(response) + ")")
    with pytest.raises(ValueError):
        asyncio.run(
            provider.count({"action": "observe_recovery", "item_id": "test"}, "observe_recovery")
        )


@pytest.mark.parametrize(
    "choice",
    [
        {"answer": "  Keep the restriction.\n"},
        {"decision": {"kind": "allow", "answer": None}},
        {"decision": {"kind": "answer", "answer": "  Keep the restriction.\n"}},
        {"decision": {"kind": "answer", "answer": "Exact"}, "answer": "Exact"},
    ],
)
def test_file_tracker_preserves_saved_typed_choice_and_legacy_answer(tmp_path, choice):
    binding = {
        "decision_id": "d" * 64,
        "branch": "work/item",
        "checkpoint": "a" * 40,
        "original_request": "Original permission and limits",
        "answered_request": "Approved question",
        **choice,
    }
    observation = {
        "state": "Ready",
        "revision": "r",
        "dispatch_revision": "v",
        "answered_assignment": binding,
    }
    provider = file_provider(
        tmp_path, "print(" + repr(json.dumps({"observe_recovery": observation})) + ")"
    )
    result = asyncio.run(
        provider.count({"action": "observe_recovery", "item_id": "test"}, "observe_recovery")
    )
    assert result["answered_assignment"] == binding


@pytest.mark.parametrize(
    "choice",
    [
        {},
        {"decision": None},
        {"decision": []},
        {"decision": {"kind": "allow", "answer": "yes"}},
        {"decision": {"kind": "allow", "answer": None}, "answer": "yes"},
        {"decision": {"kind": "answer", "answer": "saved"}, "answer": "changed"},
        {"decision": {"kind": "answer", "answer": None}},
        {"decision": {"kind": "answer", "answer": "  "}},
        {"decision": {"kind": "cancel", "answer": None}},
        {"decision": {"kind": "hold", "answer": None}},
        {"decision": {"kind": "retry_blocked", "answer": "retry"}},
        {"decision": {"kind": "allow", "answer": None, "extra": True}},
    ],
)
def test_file_tracker_rejects_ambiguous_or_nonadmitting_choice(tmp_path, choice):
    binding = {
        "decision_id": "d" * 64,
        "branch": "work/item",
        "checkpoint": "a" * 40,
        "original_request": "Original permission",
        "answered_request": "Approved question",
        **choice,
    }
    observation = {
        "state": "Ready",
        "revision": "r",
        "dispatch_revision": "v",
        "answered_assignment": binding,
    }
    provider = file_provider(
        tmp_path, "print(" + repr(json.dumps({"observe_recovery": observation})) + ")"
    )
    with pytest.raises(ValueError):
        asyncio.run(
            provider.count({"action": "observe_recovery", "item_id": "test"}, "observe_recovery")
        )


@pytest.mark.parametrize(
    ("result", "expected"),
    [({"item_status": "User Action Required"}, "user_action_required"), ([], None)],
)
def test_file_tracker_reads_individual_status_for_recovery(tmp_path, result, expected):
    source = "import json,sys\nassert json.load(sys.stdin) == {'action':'item_status','item_id':'pilot'}\n"
    provider = file_provider(tmp_path, source + "print(" + repr(json.dumps(result)) + ")")
    assert asyncio.run(provider.item_status("pilot")) == expected


@pytest.mark.parametrize(
    "records",
    [
        None,
        [None],
        [["ready", "only two fields"]],
        [["bad", "pilot", "rev"]],
        [["ready", "pilot", None]],
    ],
)
def test_file_observer_rejects_invalid_dispatch_records(tmp_path, records):
    provider = file_provider(
        tmp_path, "print(" + repr(json.dumps({"dispatch_events": records})) + ")"
    )
    with pytest.raises(ValueError, match="Invalid file-provider dispatch events"):
        asyncio.run(provider.dispatch_events(epic=None, outside=False, excluded=[]))


def test_named_github_recovery_requires_a_blocked_label(tmp_path):
    provider = GitHubWorkItemProvider(str(tmp_path), "o/r", "ready", "gh")
    with pytest.raises(ValueError, match="blocked_label"):
        asyncio.run(provider.blocked_items(epic="release", excluded=[]))


@pytest.mark.parametrize("command", ["script", [], ["cmd", " "]])
def test_invalid_file_recovery_command_is_not_a_configured_writer(tmp_path, command):
    with pytest.raises(ValueError, match="recovery_command"):
        configured_provider(
            {
                "project": str(tmp_path),
                "work_item_provider": {
                    "type": "file",
                    "command": ["observe"],
                    "recovery_command": command,
                },
            }
        )


def test_registered_assignment_revalidates_exact_ready_binding_and_primary_locator(tmp_path):
    import subprocess

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    project = tmp_path / "project"
    workspace = tmp_path / "saved-work"
    project.mkdir()
    git(project, "init", "-b", "main")
    git(project, "config", "user.email", "test@example.invalid")
    git(project, "config", "user.name", "Harness test")
    item_path = project / "backlog/ready/resumable-assignment.md"
    item_path.parent.mkdir(parents=True)
    item_path.write_text("Status: Ready\nWork Item ID: pilot\n\n## Task\nResume it.\n")
    git(project, "add", ".")
    git(project, "commit", "-m", "Ready pilot")
    git(project, "worktree", "add", "-b", "work/pilot", str(workspace))
    historical_candidate = git(workspace, "rev-parse", "HEAD")
    (workspace / "checkpoint.txt").write_text("registered assignment\n")
    git(workspace, "add", "checkpoint.txt")
    git(workspace, "commit", "-m", "Record assignment checkpoint")
    tip = git(workspace, "rev-parse", "HEAD")
    assigned_item = workspace / "backlog/ready/resumable-assignment.md"
    assigned_item.write_text(assigned_item.read_text() + "\nUnpublished progress.\n")
    (workspace / "dirty.txt").write_bytes(b"preserve these exact bytes\x00\xff")
    observation = {
        "state": "Ready",
        "revision": "record-v1",
        "dispatch_revision": "ready-v1",
        "future_observation_field": {"retained": True},
        "primary_locator": {
            "path": "backlog/ready/resumable-assignment.md",
            "revision": "record-v1",
        },
        "verified_assignment": {
            "branch": "work/pilot",
            "path": "backlog/ready/resumable-assignment.md",
            "commit": tip,
            "worktree": str(workspace),
            "unpublished": True,
        },
        "reconciliation": {
            "fingerprint": "facts-v1",
            "detail": "Preserve unpublished assignment bytes.",
            "future_reconciliation_field": "ignored",
            "facts": {
                "revision": "ready-v1",
                "trigger": "Preparation refused for Ready revision ready-v1",
                "state": "Ready",
                "assignment": {
                    "ref": "refs/heads/work/pilot",
                    "tip": tip,
                    "path": "backlog/ready/resumable-assignment.md",
                    "bound": True,
                    "workspace": str(workspace),
                    "state": "Running",
                    "candidate": historical_candidate,
                    "on_branch": True,
                    "unpublished": True,
                },
                "owner": None,
                "issue": None,
                "clean": True,
                "dependencies": [],
                "unfinished": [],
                "diagnostics": [],
                "question": None,
                "future_fact": "ignored",
            },
        },
    }
    provider = FileWorkItemProvider(
        str(project),
        ["backlog/ready"],
        "status-folders",
        ["observe"],
        recovery_command=["recover"],
    )
    provider.count = AsyncMock(return_value=observation)

    assignment = asyncio.run(provider.registered_assignment("pilot", "ready-v1"))

    assert assignment == {
        "binding": {"id": "pilot", "worktree": str(workspace), "branch": "work/pilot"},
        "payload": {
            "primary_locator": "backlog/ready/resumable-assignment.md",
            "ready_revision": "ready-v1",
            "checkpoint_path": "backlog/ready/resumable-assignment.md",
            "checkpoint_tip": tip,
            "preserve_dirty_work": True,
            "preserve_outstanding_gates": True,
        },
    }
    provider.count.assert_awaited_once_with(
        {
            "action": "observe_recovery",
            "item_id": "pilot",
            "reconciliation": {"evidence": "Preparation refused for Ready revision ready-v1"},
        },
        "observe_recovery",
        command=["recover"],
    )
    assert (workspace / "dirty.txt").read_bytes() == b"preserve these exact bytes\x00\xff"
    assert assigned_item.read_text().endswith("Unpublished progress.\n")


@pytest.mark.parametrize(
    "fault",
    [
        "changed_revision",
        "pending_question",
        "diagnostics",
        "issue",
        "wrong_branch",
        "wrong_commit",
        "wrong_path",
        "missing_workspace",
    ],
)
def test_registered_assignment_rejects_changed_or_unverified_facts(tmp_path, fault):
    import copy
    import subprocess

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    project = tmp_path / "project"
    workspace = tmp_path / "workspace"
    project.mkdir()
    git(project, "init", "-b", "main")
    git(project, "config", "user.email", "test@example.invalid")
    git(project, "config", "user.name", "Harness test")
    path = project / "backlog/ready/pilot.md"
    path.parent.mkdir(parents=True)
    path.write_text("Work Item ID: pilot\nStatus: Ready\n")
    git(project, "add", ".")
    git(project, "commit", "-m", "Ready")
    git(project, "worktree", "add", "-b", "work/pilot", str(workspace))
    tip = git(workspace, "rev-parse", "HEAD")
    facts = {
        "revision": "ready-v1",
        "trigger": "Preparation refused for Ready revision ready-v1",
        "state": "Ready",
        "assignment": {
            "ref": "refs/heads/work/pilot",
            "tip": tip,
            "path": "backlog/ready/pilot.md",
            "bound": True,
            "workspace": str(workspace),
        },
        "owner": None,
        "issue": None,
        "clean": True,
        "dependencies": [],
        "unfinished": [],
        "diagnostics": [],
        "question": None,
    }
    observation = {
        "state": "Ready",
        "revision": "record-v1",
        "dispatch_revision": "ready-v1",
        "primary_locator": {"path": "backlog/ready/pilot.md", "revision": "record-v1"},
        "verified_assignment": {
            "branch": "work/pilot",
            "path": "backlog/ready/pilot.md",
            "commit": tip,
            "worktree": str(workspace),
            "unpublished": False,
        },
        "reconciliation": {"fingerprint": "one", "facts": facts, "detail": None},
    }
    broken = copy.deepcopy(observation)
    broken_facts = broken["reconciliation"]["facts"]
    if fault == "changed_revision":
        broken["dispatch_revision"] = "ready-v2"
    elif fault == "pending_question":
        broken_facts["question"] = {"resolved": False}
    elif fault == "diagnostics":
        broken_facts["diagnostics"] = ["ambiguous owner"]
    elif fault == "issue":
        broken_facts["issue"] = "owner conflict"
    elif fault == "wrong_branch":
        broken["verified_assignment"]["branch"] = "work/other"
    elif fault == "wrong_commit":
        broken["verified_assignment"]["commit"] = "0" * 40
    elif fault == "wrong_path":
        broken["verified_assignment"]["path"] = "backlog/ready/other.md"
    else:
        broken["verified_assignment"]["worktree"] = str(tmp_path / "missing")
    provider = FileWorkItemProvider(
        str(project),
        ["backlog/ready"],
        "status-folders",
        ["observe"],
        recovery_command=["recover"],
    )
    provider.count = AsyncMock(return_value=broken)

    assert asyncio.run(provider.registered_assignment("pilot", "ready-v1")) is None


def test_git_commit_hint_tracks_current_checkout_and_preserves_last_good_observation(tmp_path):
    import subprocess
    from pathlib import Path

    from backlog_harness.work_item_provider import GitCommitWatch

    def git(repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    assert GitCommitWatch.open(tmp_path) is None
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.email", "wake@example.invalid")
    git(tmp_path, "config", "user.name", "Wake test")
    watch = GitCommitWatch.open(tmp_path)
    assert not watch.changed()
    git(tmp_path, "commit", "--allow-empty", "-m", "First")
    assert watch.changed() and not watch.changed()
    git(tmp_path, "pack-refs", "--all", "--prune")
    assert watch.changed() and not watch.changed()
    other = tmp_path / "other"
    git(tmp_path, "worktree", "add", "-b", "other", str(other))
    linked = GitCommitWatch.open(other)
    git(other, "commit", "--allow-empty", "-m", "Independent branch")
    assert linked.changed() and not watch.changed()
    git(other, "checkout", "--detach", "HEAD")
    assert linked.changed()
    head = Path(git(other, "rev-parse", "--absolute-git-dir")) / "HEAD"
    original = head.read_bytes()
    head.unlink()
    assert not linked.changed()
    head.write_bytes(b"ref: ../../outside\n")
    assert not linked.changed()
    head.write_bytes(original)
    assert not linked.changed()


@pytest.mark.parametrize("awaiting", ["work", [""], [42]])
def test_malformed_handoff_exclusions_refuse_admission(tmp_path, awaiting):
    provider = file_provider(
        tmp_path,
        "print("
        + repr(
            json.dumps(
                {
                    "ready_count": 1,
                    "awaiting_integration": awaiting,
                }
            )
        )
        + ")",
    )
    with pytest.raises(ValueError, match="awaiting integration"):
        count(provider)


def test_file_blocked_count_rejects_inconsistent_inventory(tmp_path):
    provider = file_provider(tmp_path, 'print(\'{"blocked_count":1,"blocked_items":[]}\')')
    with pytest.raises(ValueError, match="count disagrees"):
        asyncio.run(provider.blocked_selection(epic=None, excluded=[]))


def test_blocked_selection_accepts_legacy_count_and_named_blockers(tmp_path):
    provider = file_provider(tmp_path, "print('{\"blocked_count\":0}')")
    assert asyncio.run(provider.blocked_selection(epic=None, excluded=[])) == (0, None)
    provider = file_provider(tmp_path, 'print(\'{"blocked_count":0,"blocked_items":[]}\')')
    assert asyncio.run(provider.blocked_selection(epic=None, excluded=[])) == (0, [])
    assert (
        asyncio.run(
            provider.count(
                {"excluded": []},
                "blocked_count",
                command=[sys.executable, "-c", "print('{\"blocked_count\":0}')"],
            )
        )
        == 0
    )
