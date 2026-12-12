"""Real subprocesses and Git worktrees in a separate, disposable test project."""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backlog_harness.cli import Events
from backlog_harness.engine import Harness
from backlog_harness.process import Agents

FIXTURE = Path(__file__).parent / "fixtures" / "project_agent.py"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Harness test project")
    (root / "fixture.json").write_text(json.dumps({"main": str(root), "control": str(control)}))
    (root / "check.py").write_text(
        "from pathlib import Path\n"
        "assert all(p.read_text() == 'verified' for p in Path('products').glob('*.txt'))\n"
    )
    (root / "README.md").write_text("Separate disposable harness test project.\n")
    (root / "backlog" / "ready").mkdir(parents=True)
    git(root, "add", ".")
    git(root, "commit", "-m", "Create separate test project")
    config = {
        "project": str(root),
        "state": str(tmp_path / "state"),
        **{
            role: [sys.executable, str(FIXTURE.resolve())]
            for role in ("access", "development", "merge")
        },
        "access_timeout": 3,
    }
    return root, control, config


def add(root, identity, **fields):
    path = root / "backlog" / "ready" / f"{identity}.json"
    path.write_text(json.dumps({"id": identity, "status": "ready", **fields}))
    git(root, "add", ".")
    git(root, "commit", "-m", f"Create {identity}")


async def until(predicate, timeout=10):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


async def execute(config, predicate, **options):
    events = Events(config["state"])
    agents = Agents(config, events)
    options.setdefault("timeout", 3)
    harness = Harness(
        agents,
        agents.deliver,
        agents.integrate,
        events,
        poll_interval=0.04,
        merge_interval=0.1,
        **options,
    )
    task = asyncio.create_task(harness.run())
    try:
        await until(lambda: predicate(harness) or task.done())
        if task.done() or (harness.epic and harness.complete and not harness.active):
            await asyncio.wait_for(task, 10)
        assert predicate(harness)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return harness


def test_parallel_delivery_dependencies_defects_and_merge(project):
    root, control, config = project
    add(root, "a", epic="release", mode="blocking_defect", commit_delay=0.25)
    add(root, "b", epic="release", dependencies=["a"])
    add(root, "outside", mode="unrelated_defect")

    async def scenario():
        h = await execute(config, lambda h: h.complete and not h.active, epic="release", capacity=2)
        assert h.complete

    asyncio.run(scenario())
    assert (root / "backlog/completed/a.json").exists()
    assert (root / "backlog/completed/b.json").exists()
    assert (root / "backlog/completed/a-defect.json").exists()
    # The unrelated item is published by its delivery merge; the harness can then select it.
    assert list((root / "backlog").glob("*/outside-defect.json"))
    entries = [
        json.loads(line)
        for line in (Path(config["state"]) / "activities.jsonl").read_text().splitlines()
    ]
    dispatched = [e["item"] for e in entries if e["event"] == "dispatched"]
    assert dispatched[:2] == ["a", "outside"]
    assert dispatched.count("a") == 1
    assert dispatched.count("b") == 1
    assert int((control / "a.attempts").read_text()) == 1
    subprocess.run([sys.executable, str(root / "check.py")], cwd=root, check=True)


@pytest.mark.parametrize("mode", ["interrupted", "restart", "transient"])
def test_real_process_recovery_and_retry(project, mode):
    root, control, config = project
    add(root, "one", mode=mode)
    asyncio.run(execute(config, lambda h: (root / "backlog/completed/one.json").exists()))
    workspace = root.parent / "worktrees/one"
    assert int((control / "one.attempts").read_text()) == 2
    if mode != "transient":
        assert (workspace / "unrelated.txt").read_text() == "preserve me"
        assert git(workspace, "branch", "--show-current") == "item/one"
    if mode == "interrupted":
        assert (workspace / "partial.txt").read_text() == "resumed"
    elif mode == "restart":
        assert not (workspace / "partial.txt").exists()


@pytest.mark.parametrize(
    "mode,folder", [("failure", "user-action-required"), ("user_action", "user-action-required")]
)
def test_nondelivery_checkpoint_is_published_without_product_delivery(project, mode, folder):
    root, control, config = project
    add(root, "one", mode=mode)
    workspace = root.parent / "worktrees/one"
    target = workspace / "backlog" / folder / "one.json"
    asyncio.run(
        execute(
            config, lambda h: (root / "backlog" / folder / "one.json").exists() and not h.active
        )
    )
    assert not (root / "backlog/ready/one.json").exists()
    assert not (root / "products/one.txt").exists()
    assert int((control / "one.attempts").read_text()) == 1
    if mode == "user_action":
        assert "Human user:" in json.loads(target.read_text())["question"]
    else:
        escalated = json.loads((root / "backlog" / folder / "one.json").read_text())
        assert escalated["reason"] == "Nontransient failure: fixture failure"
        assert escalated["question"].endswith("?")
        assert not (root / "backlog/holding/one.json").exists()


def test_failed_combined_tests_prevent_merge(project):
    root, control, config = project
    add(root, "one", mode="bad_merge")
    before = git(root, "rev-parse", "HEAD")
    asyncio.run(execute(config, lambda h: (control / "merge-rejected").exists()))
    assert git(root, "rev-parse", "HEAD") == before
    assert not (root / "products/one.txt").exists()
    assert (root / "backlog/ready/one.json").exists()


def test_actual_timeout_processes_are_reaped_before_escalation(project):
    root, _, config = project
    add(root, "one", mode="timeout")
    target = root / "backlog/user-action-required/one.json"
    asyncio.run(execute(config, lambda h: target.exists() and not h.active, timeout=0.12))
    events = [
        json.loads(line)
        for line in (Path(config["state"]) / "activities.jsonl").read_text().splitlines()
    ]
    started = [e for e in events if e["event"] == "agent_started" and e["role"] == "development"]
    stopped = {e["invocation"] for e in events if e["event"] == "agent_group_stopped"}
    assert len(started) == 3
    timeouts = [e for e in events if e["event"] == "development_timeout"]
    assert {e["invocation"] for e in timeouts} == {e["invocation"] for e in started}
    assert all(e["role"] == "development" and e["item"] == "one" for e in timeouts)
    assert all(e["invocation"] in stopped for e in started)
    assert len(json.loads(target.read_text())["failures"]) == 3


def test_foreground_cli_pause_resume_and_epic_exit(project):
    import yaml

    root, _, config = project
    add(root, "one", epic="release")
    config["scheduling"] = {"poll_interval": 0.03, "merge_interval": 0.05}
    path = root.parent / "config.yaml"
    path.write_text(yaml.safe_dump(config))

    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "backlog_harness",
            "--config",
            str(path),
            "--epic",
            "release",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        events = []

        async def collect():
            while line := await process.stdout.readline():
                events.append(json.loads(line))

        reader = asyncio.create_task(collect())
        try:
            process.stdin.write(b"pause\n")
            await process.stdin.drain()
            await until(lambda: any(e["event"] == "paused" for e in events))
            await asyncio.sleep(0.1)
            assert not any(e["event"] == "dispatched" for e in events)
            process.stdin.write(b"unknown\nresume\n")
            await process.stdin.drain()
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 10)
            await reader
            assert process.returncode == 0, (await process.stderr.read()).decode()
            assert any(e["event"] == "unknown_control" for e in events)
            assert any(e["event"] == "resumed" for e in events)
            assert (root / "backlog/completed/one.json").exists()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await reader

    asyncio.run(scenario())


def test_cli_interrupt_reaps_agent_group_and_preserves_worktree(project):
    import os
    import signal

    import yaml

    root, _, config = project
    add(root, "one", mode="timeout")
    path = root.parent / "config.yaml"
    path.write_text(yaml.safe_dump(config))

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

        reader = asyncio.create_task(collect())
        try:
            await until(
                lambda: any(
                    e["event"] == "agent_output" and "Delivering one" in e["text"] for e in events
                )
            )
            process.send_signal(signal.SIGINT)
            await asyncio.wait_for(process.wait(), 10)
            await reader
            assert process.returncode == 0, (await process.stderr.read()).decode()
            assert any(e["event"] == "exiting" for e in events)
            pid = next(
                e["pid"]
                for e in events
                if e["event"] == "agent_started" and e["role"] == "development"
            )
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert (root.parent / "worktrees/one/backlog/running/one.json").exists()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await reader

    asyncio.run(scenario())


def test_provider_reconciles_legacy_candidate_and_excludes_unpublished_work(project):
    """Provider double owns reconciliation; harness only dispatches its returned item."""
    root, control, config = project
    add(root, "legacy", interrupted_candidate=True)
    add(root, "live")
    add(root, "unreviewed", approved=False)
    legacy_record = root / "backlog/ready/legacy.json"
    item = json.loads(legacy_record.read_text())
    item["status"] = "running"
    (root / "backlog/running").mkdir()
    legacy_record.unlink()
    (root / "backlog/running/legacy.json").write_text(json.dumps(item))
    git(root, "add", "backlog")
    git(root, "commit", "-m", "Record legacy assignment")
    worktrees = root.parent / "worktrees"
    worktrees.mkdir()
    for identity, status in [
        ("legacy", "running"),
        ("live", "running"),
        ("unreviewed", "awaiting-merge"),
    ]:
        workspace = worktrees / identity
        git(root, "worktree", "add", "-b", "item/" + identity, str(workspace), "main")
        if identity != "legacy":
            old = workspace / f"backlog/ready/{identity}.json"
            record = json.loads(old.read_text())
            record["status"] = status
            old.unlink()
            target = workspace / f"backlog/{status}/{identity}.json"
            target.parent.mkdir(exist_ok=True)
            target.write_text(json.dumps(record))
        (workspace / f"{identity}-candidate.txt").write_text("preserve candidate")
        git(workspace, "add", ".")
        git(workspace, "commit", "-m", f"Preserve {identity} candidate")
    legacy = worktrees / "legacy"
    candidate = git(legacy, "rev-parse", "HEAD")
    (legacy / "unrelated.txt").write_text("keep local")
    other_heads = {i: git(worktrees / i, "rev-parse", "HEAD") for i in ("live", "unreviewed")}
    asyncio.run(
        execute(
            config,
            lambda h: (
                "backlog/completed/legacy.json"
                in git(root, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
            ),
        )
    )
    git(root, "merge-base", "--is-ancestor", candidate, "HEAD")
    assert (root / "legacy-candidate.txt").read_text() == "preserve candidate"
    assert (legacy / "unrelated.txt").read_text() == "keep local"
    assert not (root / "unrelated.txt").exists()
    assert (control / "legacy.attempts").read_text() == "1"
    for identity, revision in other_heads.items():
        assert not (control / f"{identity}.attempts").exists()
        assert git(worktrees / identity, "rev-parse", "HEAD") == revision
        assert not (root / f"{identity}-candidate.txt").exists()


@pytest.mark.parametrize("main_change", ["unchanged", "completed", "answer", "conflict"])
def test_waiting_reconciliation_preserves_authority_and_is_idempotent(project, main_change):
    root, _control, config = project
    add(root, "one")
    workspace = root.parent / "worktrees" / "one"
    workspace.parent.mkdir()
    git(root, "worktree", "add", "-b", "item/one", str(workspace), "main")
    waiting = {
        "id": "one",
        "status": "user-action-required",
        "question": "Enable preview?",
        "candidate": "preserved-candidate",
        "decision_id": "pending-1",
    }
    (workspace / "backlog/ready/one.json").unlink()
    destination = workspace / "backlog/user-action-required/one.json"
    destination.parent.mkdir()
    destination.write_text(json.dumps(waiting))
    (workspace / "unfinished.txt").write_text("unfinished product change")
    git(workspace, "add", ".")
    git(workspace, "commit", "-m", "Record waiting checkpoint with unfinished product")
    candidate = git(workspace, "rev-parse", "HEAD")
    if main_change != "unchanged":
        p = root / "backlog/ready/one.json"
        data = json.loads(p.read_text())
        data.update(
            {
                "completed": {"status": "completed"},
                "answer": {"answer": "Approved", "decision_id": "new-answer"},
                "conflict": {"question": "Different question", "revision": "competing"},
            }[main_change]
        )
        if main_change == "completed":
            p.unlink()
            p = root / "backlog/completed/one.json"
            p.parent.mkdir()
        p.write_text(json.dumps(data))
        git(root, "add", "backlog")
        git(root, "commit", "-m", "Record newer authoritative main change")
    before = git(root, "rev-parse", "HEAD")
    unrelated = root / "unrelated.txt"
    unrelated.write_text("preserve me")
    git(root, "add", "unrelated.txt")
    staged_before = git(root, "diff", "--cached", "--", "unrelated.txt")

    async def scan():
        # Fresh provider instance has no remembered workspace mapping.
        agents = Agents(config, lambda *_args, **_fields: None)
        assert await agents.ready(1, None, False, []) == []

    asyncio.run(scan())
    after = git(root, "rev-parse", "HEAD")
    if main_change == "unchanged":
        assert after != before
        assert json.loads((root / "backlog/user-action-required/one.json").read_text()) == waiting
        assert not (root / "backlog/ready/one.json").exists()
    else:
        assert after == before
    assert not (root / "unfinished.txt").exists()
    assert git(workspace, "rev-parse", "HEAD") == candidate
    assert git(root, "diff", "--cached", "--", "unrelated.txt") == staged_before
    asyncio.run(scan())
    assert git(root, "rev-parse", "HEAD") == after


@pytest.mark.skipif(os.environ.get("RUN_CODEX_LIVE") != "1", reason="Authenticated live model test")
def test_live_access_reconciles_waiting_without_product_merge(project):
    root, _control, config = project
    (root / "AGENTS.md").write_text("""# Isolated lifecycle publication test project
The file work-item provider is JSON files under backlog/<status>/<id>.json.
The configured primary branch is main and this is its primary checkout.
Use Git history and registered worktrees to reconcile item records. Assigned branch
item/<id> and sibling worktrees/<id> are the canonical assignments. Do not implement
product work, run project_agent.py, or mutate other projects. You own main-side
lifecycle publication for this request. Commit only owned record paths and preserve
unrelated staged data. Status and folder must agree. There is no claim service.
Before each write re-read the primary item and confirm it has not changed.
Questions, decision IDs, candidates and history are opaque evidence to preserve.
A newer main answer with unresolved competing question evidence must not be
replaced or dispatched: report the conflict. Completed main items stay completed.
Verify committed readback. Do not append unchanged scan notes. Product acceptance
is independent of lifecycle publication; never merge unfinished product files.
""")
    git(root, "add", "AGENTS.md")
    git(root, "commit", "-m", "Define isolated provider conventions")
    for name in ["waiting", "completed", "conflict", "answered"]:
        add(root, name)
        workspace = root.parent / "worktrees" / name
        workspace.parent.mkdir(exist_ok=True)
        git(root, "worktree", "add", "-b", "item/" + name, str(workspace), "main")
        p = workspace / "backlog/ready" / (name + ".json")
        record = json.loads(p.read_text())
        record.update(
            status="user-action-required",
            question="Enable preview?",
            candidate="candidate-" + name,
            decision_id="pending-" + name,
            owner="Human user",
            next_action="Answer the preview question",
            waiting_since="2026-10-04T10:00:00Z",
        )
        p.unlink()
        p = workspace / "backlog/user-action-required" / (name + ".json")
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps(record))
        (workspace / "unfinished.txt").write_text("Never publish this product file")
        git(workspace, "add", ".")
        git(workspace, "commit", "-m", "Waiting checkpoint")
        if name != "waiting":
            p = root / "backlog/ready" / (name + ".json")
            current = json.loads(p.read_text())
            if name == "completed":
                current["status"] = "completed"
                p.unlink()
                p = root / "backlog/completed" / (name + ".json")
                p.parent.mkdir(exist_ok=True)
            elif name == "answered":
                current.update(
                    answer="Use another endpoint",
                    decision_id="newer-answer",
                    question="Which endpoint?",
                )
            else:
                current["question"] = "A different pending question"
            p.write_text(json.dumps(current))
            git(root, "add", "backlog")
            git(root, "commit", "-m", "Newer authoritative main record")
    before = {p.relative_to(root): p.read_bytes() for p in (root / "backlog").glob("*/*.json")}
    heads = {p.name: git(p, "rev-parse", "HEAD") for p in (root.parent / "worktrees").iterdir()}
    (root / "unrelated.txt").write_text("Preserve staged data")
    git(root, "add", "unrelated.txt")
    index = git(root, "diff", "--cached")
    config["access"] = [
        sys.executable,
        "-m",
        "backlog_harness.codex",
        "--model",
        "gpt-6-luna",
        "--effort",
        "high",
    ]
    config["access_timeout"] = 600

    async def scan():
        agents = Agents(config, lambda *_args, **_fields: None)
        assert await agents.ready(1, None, False, []) == []

    asyncio.run(scan())
    waiting = root / "backlog/user-action-required/waiting.json"
    expected = root.parent / "worktrees/waiting/backlog/user-action-required/waiting.json"
    assert json.loads(waiting.read_text()) == json.loads(expected.read_text())
    assert not (root / "backlog/ready/waiting.json").exists()
    for path, data in before.items():
        if path.name != "waiting.json":
            assert (root / path).read_bytes() == data
    assert not (root / "unfinished.txt").exists()
    assert git(root, "diff", "--cached") == index
    for name, head in heads.items():
        assert git(root.parent / "worktrees" / name, "rev-parse", "HEAD") == head
    published = git(root, "rev-parse", "HEAD")
    asyncio.run(scan())
    assert git(root, "rev-parse", "HEAD") == published
    assert git(root, "diff", "--cached") == index


def test_waiting_reconciliation_requires_every_completed_dependency(project):
    root, _control, config = project
    add(root, "first", status="awaiting-merge")
    add(root, "second", status="running")
    add(root, "dependent", dependencies=["first", "second"])
    add(root, "legacy", status="blocked", blocker="dependencies", dependencies=["first"])
    add(root, "real-blocker", status="blocked", blocker="broken tool", dependencies=["first"])
    add(root, "missing", dependencies=["absent"])
    add(root, "cycle-a", dependencies=["cycle-b"])
    add(root, "cycle-b", dependencies=["cycle-a"])
    add(root, "approval", status="user-action-required", dependencies=["first"])

    def state(identity):
        paths = list((root / "backlog").glob(f"*/{identity}.json"))
        assert len(paths) == 1
        return json.loads(paths[0].read_text())["status"]

    def complete(identity):
        path = next((root / "backlog").glob(f"*/{identity}.json"))
        record = json.loads(path.read_text())
        record["status"] = "completed"
        destination = root / "backlog" / "completed" / path.name
        destination.parent.mkdir(exist_ok=True)
        path.unlink()
        destination.write_text(json.dumps(record))
        git(root, "add", "backlog")
        git(root, "commit", "-m", f"External completion {identity}")

    async def check():
        # Fresh Agents instance on every pass exercises restart catch-up, without Ready selection.
        agents = Agents(config, lambda *_args, **_fields: None)
        agent = await agents.integrate()
        try:
            assert (await agent.wait()).status == "success"
        finally:
            await agent.kill()

    asyncio.run(check())
    assert state("dependent") == state("legacy") == "waiting"
    assert all(state(i) == "blocked" for i in ("missing", "cycle-a", "cycle-b", "real-blocker"))
    assert state("approval") == "user-action-required"
    before = git(root, "rev-parse", "HEAD")
    asyncio.run(check())
    assert git(root, "rev-parse", "HEAD") == before
    complete("first")
    asyncio.run(check())
    assert state("legacy") == "ready"
    assert state("dependent") == "waiting"
    complete("second")
    asyncio.run(check())
    assert state("dependent") == "ready"
    assert state("real-blocker") == "blocked"
    assert state("approval") == "user-action-required"


def test_zero_ready_count_does_not_starve_waiting_reconciliation(project):
    root, _control, config = project
    add(root, "prerequisite", status="completed")
    add(root, "dependent", status="waiting", dependencies=["prerequisite"])
    counts = []

    class Provider:
        async def ready_count(self, *, epic, outside, excluded):
            records = [
                json.loads(git(root, "show", f"HEAD:{path}"))
                for path in git(
                    root, "ls-tree", "-r", "--name-only", "HEAD", "backlog"
                ).splitlines()
            ]
            count = sum(r["status"] == "ready" and r["id"] not in excluded for r in records)
            counts.append(count)
            return count

    async def scenario():
        await execute(
            config,
            lambda _h: (root / "backlog" / "completed" / "dependent.json").exists(),
            work_item_provider=Provider(),
        )

    asyncio.run(scenario())
    assert counts[0] == 0
    assert 1 in counts


def test_fixture_interrupted_status_move_preserves_readable_record(tmp_path, monkeypatch):
    import runpy

    fixture = runpy.run_path(str(FIXTURE))
    item = {"id": "one", "status": "ready", "candidate": "preserved"}
    fixture["save"](tmp_path, item)
    original_replace = Path.replace

    def interrupt(source, target):
        if source.suffix == ".json":
            raise InterruptedError("Killed before final status-folder move")
        return original_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(InterruptedError):
            fixture["save"](tmp_path, item, "running")
    _, recovered = fixture["load"](tmp_path, "one")
    assert recovered == {"id": "one", "status": "running", "candidate": "preserved"}
    fixture["save"](tmp_path, recovered, "holding")
    path, held = fixture["load"](tmp_path, "one")
    assert path == tmp_path / "backlog/holding/one.json"
    assert held["candidate"] == "preserved"


def test_evidence_driven_delivery_continues_past_blocked_work(project):
    from backlog_harness.dispatch_receipts import DispatchReceipts

    root, control, config = project
    add(root, "a-parent", mode="checkpoint")
    config["evidence_dispatch"] = True
    add(root, "b-child", dependencies=["a-parent"])
    add(root, "z-unavailable", dependencies=["missing"])
    state = Path(config["state"])
    state.mkdir()

    class Observer:
        async def dispatch_events(self, *, epic, outside, excluded):
            rows = []
            for path in (root / "backlog/ready").glob("*.json"):
                item = json.loads(path.read_text())
                if item["id"] in excluded:
                    continue
                if all(
                    (root / "backlog/completed" / f"{dep}.json").exists()
                    for dep in item.get("dependencies", [])
                ):
                    rows.append(["ready", item["id"], "requested-v1"])
            return sorted(rows)

    asyncio.run(
        execute(
            config,
            lambda _: (
                git(root, "log", "-1", "--format=%s") == "Integrate b-child after combined tests"
            ),
            receipts=DispatchReceipts(state),
            work_item_provider=Observer(),
        )
    )
    for item in ["a-parent", "b-child"]:
        assert git(root, "show", f"main:products/{item}.txt") == "verified"
        assert (control / f"{item}.attempts").read_text() == ("2" if item == "a-parent" else "1")
    assert not (control / "z-unavailable.attempts").exists()


@pytest.mark.parametrize("backend", ["agent", "count-only", "github", "timed-out-writer"])
def test_named_recovery_detects_a_false_ack_and_survives_restart(project, backend):
    from backlog_harness.work_item_provider import configured_provider

    root, control, config = project
    key = "1" if backend == "github" else "blocked-a"
    add(
        root,
        key,
        refuse_repair=backend != "timed-out-writer",
        hang_on_ready=backend == "timed-out-writer",
    )
    old = root / "backlog/ready" / (key + ".json")
    item = json.loads(old.read_text()) | {"status": "blocked"}
    destination = root / "backlog/blocked" / (key + ".json")
    destination.parent.mkdir()
    old.rename(destination)
    destination.write_text(json.dumps(item))
    git(root, "add", "backlog")
    git(root, "commit", "-m", "Record initial blocker")
    if backend == "count-only":
        counter = control / "count.py"
        counter.write_text(
            "import json,sys\nfrom pathlib import Path\nr=json.load(sys.stdin)\n"
            "print(json.dumps({'blocked_count':len(list(Path('backlog/blocked').glob('*.json')))}))\n"
        )
        config["work_item_provider"] = {"type": "file", "command": [sys.executable, str(counter)]}

    elif backend == "github":
        gh = control / "gh"
        gh.write_text(
            f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n"
            "assert sys.argv[1]=='api' and '--paginate' in sys.argv and '--slurp' in sys.argv\n"
            "issues=[{'number':1, 'html_url':'https://github.com/example/project/issues/1', "
            "'title':'1','updated_at':'fixed-version'}] if Path('backlog/blocked/1.json').exists() else []\n"
            "print(json.dumps([issues]))\n"
        )
        gh.chmod(0o755)
        config["work_item_provider"] = {
            "type": "github",
            "repository": "example/project",
            "ready_label": "Ready",
            "blocked_label": "Blocked",
            "executable": str(gh),
        }

    async def check():
        events = Events(config["state"])
        agents = Agents(config, events)
        h = Harness(
            agents,
            agents.deliver,
            agents.integrate,
            events,
            poll_interval=0.01,
            blocked_interval=0.01,
            unblock_timeout=0.8 if backend == "timed-out-writer" else 10,
            work_item_provider=configured_provider(config),
        )
        h.recovery_store.recover()
        await h.check_blocked()

    # Exercise repeated scheduler observations, including controller restart on each.
    for _ in range(9):
        time.sleep(0.03)
        asyncio.run(check())
    assessments = control / (key + ".assessments")
    before = assessments.read_bytes()
    assert 1 <= len(before.splitlines()) <= 4
    asyncio.run(check())
    assert assessments.read_bytes() == before
    assert json.loads(destination.read_text())["status"] == "blocked"
    question = root / "backlog/user-action-required" / (key + ".json")
    assert not question.exists()

    # Restore the writer. The original repair can now finish after a restart.
    record = json.loads(destination.read_text())
    record.update(refuse_repair=False, hang_on_ready=False)
    destination.write_text(json.dumps(record))
    git(root, "add", "backlog")
    git(root, "commit", "-m", "Restore the tracker")
    conf = control / "recovery.json"
    conf.write_text(json.dumps(config))
    identity = "https://github.com/example/project/issues/1" if backend == "github" else key
    recheck = [
        sys.executable,
        "-m",
        "backlog_harness",
        "--config",
        str(conf),
        "--recheck-recovery",
        identity,
    ]
    assert json.loads(subprocess.check_output(recheck))["rearmed"]
    assert not json.loads(subprocess.check_output(recheck))["rearmed"]
    for _ in range(8):
        time.sleep(0.03)
        asyncio.run(check())
        if old.exists():
            break
    assert json.loads(old.read_text())["status"] == "ready"
    assert not question.exists()
    assert git(root, "log", "--format=%s").count("Apply named recovery " + key) == 1


@pytest.mark.parametrize("mode", ["partial", "after_commit", "human_answer", "incomplete_ready"])
@pytest.mark.parametrize("observer", [False, True])
def test_interrupted_publication_is_verified_even_after_blocked_count_drops_to_zero(
    project, mode, observer
):
    from backlog_harness.dispatch_receipts import DispatchReceipts
    from backlog_harness.work_item_provider import configured_provider

    root, control, config = project
    key = "pilot"
    add(root, key, interrupted_write="partial" if mode == "human_answer" else mode)
    src = root / "backlog/ready/pilot.json"
    initial = json.loads(src.read_text()) | {"status": "blocked"}
    src.unlink()
    blocked = root / "backlog/blocked/pilot.json"
    blocked.parent.mkdir()
    blocked.write_text(json.dumps(initial))
    git(root, "add", "backlog")
    git(root, "commit", "-m", "Block the pilot")
    if observer:
        command = control / "observe.py"
        command.write_text(
            "import json,sys\nfrom pathlib import Path\nr=json.load(sys.stdin)\n"
            "present=Path('backlog/blocked/pilot.json').exists()\n"
            "print(json.dumps({'dispatch_events':[['unblock','pilot','version']] if present else []}))\n"
        )
        config.update(
            evidence_dispatch=True,
            work_item_provider={"type": "file", "command": [sys.executable, str(command)]},
        )

    def restart():
        events = Events(config["state"])
        agents = Agents(config, events)
        harness = Harness(
            agents,
            agents.deliver,
            agents.integrate,
            events,
            poll_interval=0.01,
            blocked_interval=0.01,
            work_item_provider=configured_provider(config),
            receipts=DispatchReceipts(config["state"]) if observer else None,
        )
        harness.recovery_store.recover()
        return harness

    async def tick(h):
        if observer:
            await h.evidence_cycle()
            if h.recovery_job:
                await h.recovery_job
        else:
            await h.check_blocked()

    h = restart()
    asyncio.run(tick(h))
    assert not blocked.exists() and len(h.recovery_store.pending_writes()) == 1
    path = root / "backlog/user-action-required/pilot.json"
    if mode == "human_answer":
        state = json.loads(path.read_text()) | {
            "status": "holding",
            "last_update": "new human decision",
        }
        path.unlink()
        path = root / "backlog/holding/pilot.json"
        path.parent.mkdir()
        path.write_text(json.dumps(state))
        git(root, "add", "backlog")
        git(root, "commit", "-m", "User paused the pilot")
    time.sleep(0.03)
    resumed = restart()
    asyncio.run(tick(resumed))
    if mode == "incomplete_ready":
        assert len(resumed.recovery_store.pending_writes()) == 1
        assert not path.exists()
        # The tracker becomes writable after two partial writes. Resume the same operation.
        (control / "finish-partial").touch()
        await_next = restart()
        time.sleep(0.03)
        asyncio.run(tick(await_next))
        path = root / "backlog/ready/pilot.json"
    assert resumed.recovery_store.pending_writes() == []
    assert len((control / "pilot.assessments").read_text().splitlines()) == 1
    result = json.loads(path.read_text())
    if mode == "human_answer":
        assert result["status"] == "holding" and result["last_update"] == "new human decision"
        assert not result.get("question")
    elif mode == "incomplete_ready":
        assert result["status"] == "ready" and not result.get("question")
        assert result["instructions"] == "Run the release check."
    else:
        assert result["question"] == "Which release should the pilot verify?"
        assert result["status"] == "user-action-required" and len(result["options"]) == 2
        assert git(root, "log", "--format=%s").count("Apply named recovery pilot") == 1


def test_count_only_keeps_repeatedly_declined_repair_ready_for_retry(project):
    root, control, config = project
    add(root, "pilot", decline_preparation=True)
    src = root / "backlog/ready/pilot.json"
    item = json.loads(src.read_text()) | {"status": "blocked"}
    src.unlink()
    blocked = root / "backlog/blocked/pilot.json"
    blocked.parent.mkdir()
    blocked.write_text(json.dumps(item))
    git(root, "add", "backlog")
    git(root, "commit", "-m", "Block the pilot")
    refusals = control / "pilot.refusals"

    def declined_twice(harness):
        return (
            refusals.exists()
            and len(refusals.read_text().splitlines()) >= 2
            and not harness.recovery_store.pending_writes()
            and any(
                "workspace" in (reason or "")
                for _, _, reason in harness.recovery_store.ready_handoffs()
            )
        )

    h = asyncio.run(
        execute(
            config,
            declined_twice,
            blocked_interval=0.05,
        )
    )
    [(identity, _, reason)] = h.recovery_store.ready_handoffs()
    assert identity == "pilot" and "workspace" in reason
    assert len((control / "pilot.assessments").read_text().splitlines()) == 2
    assert len(refusals.read_text().splitlines()) >= 2
    assert json.loads((root / "backlog/ready/pilot.json").read_text())["status"] == "ready"
    assert not (root / "backlog/user-action-required/pilot.json").exists()


def configure_file_observer(root, config):
    # Use committed tracker files for admission. A lost worker cannot publish via this reader.
    reader = root.parent / "observe.py"
    reader.write_text(
        "import hashlib,json,sys,subprocess\n"
        "r=json.load(sys.stdin); files=subprocess.check_output(['git','ls-tree','-r','--name-only','HEAD','backlog'],text=True).splitlines()\n"
        "items=[json.loads(subprocess.check_output(['git','show','HEAD:'+f])) for f in files if f.endswith('.json')]\n"
        "if r['action']=='dispatch_events': answer=[['ready',i['id'],hashlib.sha256(json.dumps(i,sort_keys=True).encode()).hexdigest()] for i in items if i['status']=='ready' and i['id'] not in r['excluded']]\n"
        "else: answer=next((i['status'] for i in items if i['id']==r['item_id']),None)\n"
        "print(json.dumps({r['action']:answer}))\n"
    )
    config.update(
        evidence_dispatch=True,
        work_item_provider={
            "type": "file",
            "layout": "status-field",
            "paths": ["backlog/ready"],
            "command": [sys.executable, str(reader)],
        },
    )


@pytest.mark.parametrize("observer", [False, True], ids=["named-inventory", "file-observer"])
def test_restart_keeps_retry_limit_and_recovers_unacknowledged_question(project, observer):
    import signal

    from backlog_harness.dispatch_receipts import DispatchReceipts

    root, control, config = project
    add(root, "a", mode="repeat_failure")
    add(root, "b", mode="controlled")
    config["thread_cleanup"] = {"enabled": False}
    config["scheduling"] = {
        "capacity": 1,
        "poll_interval": 0.04,
        "blocked_interval": 900,
        "merge_interval": 0.2,
        "heartbeat_interval": 0.1,
    }
    if observer:
        configure_file_observer(root, config)
    path = root.parent / "config.json"
    path.write_text(json.dumps(config))
    state = Path(config["state"])
    database = state if observer else state / "blocked-recovery"
    question = root / "backlog/user-action-required/a.json"

    async def scenario():
        with (root.parent / "controller.log").open("w") as log:

            async def run_until(predicate, trigger=None):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "backlog_harness",
                    "--config",
                    str(path),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                try:
                    if trigger:
                        await trigger()
                    await until(lambda: process.returncode is not None or predicate(), timeout=20)
                    assert process.returncode is None
                finally:
                    if process.returncode is None:
                        process.send_signal(signal.SIGINT)
                    await asyncio.wait_for(process.wait(), 10)

            await run_until(lambda: (control / "retry-started").exists())
            (control / "resume-retry").touch()

            async def restore_publication_after_other_work():
                await until(lambda: (control / "question-requested").exists())
                await until(lambda: (control / "b.attempts").exists())
                (control / "allow-question").touch()

            await run_until(
                lambda: (control / "question-committed").exists(),
                restore_publication_after_other_work,
            )
            assert question.exists()
            store = DispatchReceipts(database)
            assert store.saved_write("a")
            await run_until(lambda: not store.saved_write("a"))
            assert len(json.loads(question.read_text())["failures"]) == 3
            assert not store.has_recovery("a")
            # Publish an explicit answer through the tracker, then observe a new retry in the same workspace.
            answer = json.loads(question.read_text())
            answer.update(status="ready", release_target="staging")
            answer.pop("question")
            ready = root / "backlog/ready/a.json"
            question.rename(ready)
            ready.write_text(json.dumps(answer))
            git(root, "add", "backlog")
            git(root, "commit", "-m", "Select staging and authorize another attempt")
            config["scheduling"]["capacity"] = 2
            path.write_text(json.dumps(config))
            await run_until(lambda: (control / "authorized-retry-started").exists())

    asyncio.run(scenario())
    events = [json.loads(line) for line in (state / "activities.jsonl").read_text().splitlines()]
    assert [
        row["retry"] for row in events if row["event"] == "retry_pending" and row["item"] == "a"
    ] == [1, 2, 1]
    assert (
        control / "a.attempts"
    ).read_text() == "6"  # Includes the explicitly resumed and newly authorized work.
    assert git(root, "log", "--format=%s").count("Publish question about failed attempt") == 1
    assert DispatchReceipts(database).has_recovery("a")


@pytest.mark.parametrize("observer", [False, True], ids=["named-inventory", "file-observer"])
def test_abrupt_restart_retains_developer_after_edit_and_starts_independent_work(project, observer):
    import signal

    root, control, config = project
    add(root, "a", mode="controlled")
    config.update(
        scheduling={"capacity": 2, "poll_interval": 0.05, "heartbeat_interval": 0.1},
        thread_cleanup={"enabled": False},
    )
    if observer:
        configure_file_observer(root, config)
    path = root.parent / "config.json"
    path.write_text(json.dumps(config))
    state = Path(config["state"])

    async def scenario():
        async def start(log, *, simulate_denial=False):
            launch = ["-m", "backlog_harness"]
            if simulate_denial:
                launch = [
                    "-c",
                    """
from backlog_harness import engine
from backlog_harness.cli import main
check = engine.group_alive
remaining = 2
def observe(pid):
    global remaining
    alive = check(pid)
    if not alive and remaining:
        remaining -= 1
        raise PermissionError("Cannot confirm process-group exit yet")
    return alive
engine.group_alive = observe
main()
""",
                ]
            return await asyncio.create_subprocess_exec(
                sys.executable,
                *launch,
                "--config",
                str(path),
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        old_group = None
        with (root.parent / "runner.log").open("w") as log:
            runner = await start(log)
            try:
                await until(lambda: (control / "a.started").is_file())
                old_pid = int((control / "a.started").read_text())
                old_group = os.getpgid(old_pid)
                runner.kill()
                await runner.wait()
                add(root, "a", mode="controlled", instruction="Updated acceptance example")
                add(root, "b", mode="controlled")
                runner = await start(log, simulate_denial=True)
                await until(lambda: (control / "b.started").is_file(), timeout=15)

                def both_running():
                    beat = json.loads((state / "heartbeat.json").read_text())
                    return {
                        a["item"] for a in beat["active_invocations"] if a["role"] == "development"
                    } == {"a", "b"}

                await until(both_running)
                workers = json.loads((state / "heartbeat.json").read_text())["active_invocations"]
                original = next(row["invocation"] for row in workers if row["item"] == "a")
                assert int((control / "a.started").read_text()) == old_pid
                assert (control / "a.attempts").read_text() == "1"
                os.kill(old_pid, 0)
                # Restore the accepted scope so the original delivery can merge cleanly.
                add(root, "a", mode="controlled")
                (control / "a.release").touch()
                await until(lambda: (root / "backlog/completed/a.json").is_file(), timeout=12)
                assert (control / "a.attempts").read_text() == "1"
                assert (root / "products/a.txt").read_text() == "verified"
                assert "Resuming a after release" in (state / original / "output.log").read_text()
                events = [
                    json.loads(line)
                    for line in (state / "activities.jsonl").read_text().splitlines()
                ]
                assert (
                    sum(
                        event["event"] == "worker_observation_unavailable"
                        and event.get("invocation") == original
                        for event in events
                    )
                    == 1
                )
            finally:
                if runner.returncode is None:
                    runner.send_signal(signal.SIGINT)
                    await asyncio.wait_for(runner.wait(), 10)
                if old_group is not None:
                    try:
                        os.killpg(old_group, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    asyncio.run(scenario())


def test_unavailable_status_frees_developer_slot_while_named_check_runs(project):
    root, control, config = project
    add(root, "a", mode="interrupted")
    add(root, "b", mode="controlled")
    (control / "offline-status").touch()
    decision = root / "backlog/user-action-required/a.json"
    h = asyncio.run(
        execute(
            config,
            lambda h: decision.exists() and not h.recovery_store.review_items(),
            capacity=1,
            blocked_interval=900,
        )
    )
    assert (control / "check-started").exists()
    assert (control / "b.started").exists()
    assert (control / "a.attempts").read_text() == "1"
    assert json.loads(decision.read_text())["question"] == "Which environment should this test use?"
    assert not h.recovery_store.open_outages()
    assert (
        git(root, "log", "--format=%s").count("Publish the outstanding environment decision") == 1
    )
