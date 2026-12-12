"""Deterministic agents for an isolated Git test project, never a real backlog."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def load(root, identity):
    matches = list((root / "backlog").glob(f"*/{identity}.json"))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one item {identity} in {root}, got {matches}")
    return matches[0], json.loads(matches[0].read_text())


def save(root, item, status=None):
    identity = item["id"]
    if status:
        item["status"] = status
    destination = root / "backlog" / item["status"] / f"{identity}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    existing = list((root / "backlog").glob(f"*/{identity}.json"))
    assert len(existing) <= 1
    current = existing[0] if existing else destination
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(item, indent=2) + "\n")
    # Retain one complete record even if the timeout kills us before the move.
    temporary.replace(current)
    current.replace(destination)


def commit(root, message):
    git(root, "add", "--all")
    if git(root, "status", "--porcelain"):
        git(root, "commit", "-m", message)


def committed_items(root):
    revision = git(root, "rev-parse", "HEAD")
    paths = git(root, "ls-tree", "-r", "--name-only", revision, "backlog").splitlines()
    return [
        json.loads(git(root, "show", f"{revision}:{path}"))
        for path in paths
        if path.endswith(".json")
    ]


def reconcile_waiting(request, main, control):
    """Fixture provider publishes only proven waiting checkpoints, never product files."""
    assert "Reconcile lifecycle before selecting" in request["instruction"]
    for worktree in sorted((main.parent / "worktrees").glob("*")):
        if not (worktree / ".git").exists():
            continue
        for checkpoint in committed_items(worktree):
            identity = checkpoint["id"]
            if identity in request["excluded"]:
                continue
            if checkpoint["status"] not in {
                "user-action-required",
                "waiting",
                "holding",
                "blocked",
            }:
                continue
            current_path, current = load(main, identity)
            if current == checkpoint or current["status"] == "completed":
                continue
            base = git(main, "merge-base", "HEAD", git(worktree, "rev-parse", "HEAD"))
            base_paths = git(main, "ls-tree", "-r", "--name-only", base, "backlog").splitlines()
            base_path = next(path for path in base_paths if path.endswith(f"/{identity}.json"))
            original = json.loads(git(main, "show", f"{base}:{base_path}"))
            if current != original:
                (control / f"{identity}.conflict").write_text("Divergent provider revisions")
                continue
            if git(worktree, "status", "--porcelain", "--", "backlog"):
                continue
            save(main, checkpoint)
            destination = main / "backlog" / checkpoint["status"] / f"{identity}.json"
            git(main, "add", "--", str(current_path), str(destination))
            git(
                main,
                "commit",
                "--only",
                "-m",
                f"Publish {identity} waiting checkpoint",
                "--",
                str(current_path),
                str(destination),
            )
            assert load(main, identity)[1] == checkpoint


def access(request, root, main, control):
    action = request["action"]

    def revision(item):
        return hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()

    if action == "blocked_items":
        return {
            "items": [
                {"id": i["id"], "title": i["id"], "revision": revision(i)}
                for i in committed_items(main)
                if i["status"] == "blocked"
                and i["id"] not in request["excluded"]
                and (not request["epic"] or request["epic"] == i.get("epic"))
            ]
        }
    if action in {"observe_recovery", "assess_recovery", "apply_recovery"}:
        _, current = load(main, request["target_item"].rsplit("/", 1)[-1])
        state = current["status"].replace("-", " ").title()
        if action == "observe_recovery":
            if request.get("expected_proposal"):
                current = next(i for i in committed_items(main) if i["id"] == current["id"])
                state = current["status"].replace("-", " ").title()
            return {
                "state": state,
                "title": current["id"],
                "revision": revision(current),
                "dispatch_revision": revision(current),
                "unfinished_prerequisites": [],
                **(
                    {"in_scope": current.get("epic") == request["epic"]}
                    if request.get("epic")
                    else {}
                ),
                **(
                    {"current_update": current.get("last_update") == request["recovery_update_id"]}
                    if "recovery_update_id" in request
                    else {}
                ),
                **(
                    {
                        "handoff_confirmed": (
                            state != "User Action Required" or bool(current.get("question"))
                        )
                        and all(
                            current.get(k) == v
                            for k, v in (
                                request["expected_proposal"]["work_item_update"] or {}
                            ).items()
                        )
                    }
                    if "expected_proposal" in request
                    else {}
                ),
            }
        if action == "assess_recovery":
            with (control / (current["id"] + ".assessments")).open("a") as stream:
                print("assessed", file=stream)
            if current.get("interrupted_write") == "incomplete_ready":
                return {
                    "next_status": "Ready",
                    "work_item_update": {"instructions": "Run the release check."},
                }
            if current.get("interrupted_write"):
                return {
                    "next_status": "User Action Required",
                    "work_item_update": {
                        "question": "Which release should the pilot verify?",
                        "context": "Two releases are supported.",
                        "options": ["Use release one.", "Use release two."],
                    },
                }
            return {"next_status": "Ready", "work_item_update": None}
        if request["revision"] != revision(current):
            return {"state": state, "detail": "Changed", "stale": True}
        proposal = request["proposal"]
        if current.get("refuse_repair") and proposal["next_status"] == "Ready":
            return {"state": "Ready", "detail": "Incorrect acknowledgement", "stale": False}
        if current.get("hang_on_ready") and proposal["next_status"] == "Ready":
            time.sleep(20)
        first_write = "last_update" not in current
        current["last_update"] = request["recovery_update_id"]
        if (
            current.get("interrupted_write") == "incomplete_ready"
            and proposal["next_status"] == "Ready"
            and not (control / "finish-partial").exists()
        ):
            save(main, current, "ready")
            commit(main, "Incomplete recovery " + current["id"])
            return {"state": "Ready", "detail": "Partial update", "stale": False}
        if current.get("interrupted_write") == "partial" and first_write:
            save(main, current, "user-action-required")
            commit(main, "Interrupted recovery " + current["id"])
            raise OSError("Tracker stopped after changing status")
        if proposal["work_item_update"]:
            current.update(proposal["work_item_update"])
        save(main, current, proposal["next_status"].lower().replace(" ", "-"))
        commit(main, "Apply named recovery " + current["id"])
        if current.get("interrupted_write") == "after_commit" and first_write:
            raise OSError("Lost acknowledgement")
        return {"state": proposal["next_status"], "detail": "Applied", "stale": False}
    if action == "blocked_count":
        return {
            "blocked_count": sum(
                i["status"] == "blocked"
                and i["id"] not in request["excluded"]
                and (not request["epic"] or i.get("epic") == request["epic"])
                for i in committed_items(main)
            )
        }
    if action == "ready":
        reconcile_waiting(request, main, control)
        known = {i["id"]: Path(i["worktree"]) for i in request["workspaces"]}
        selected = []
        committed = committed_items(main)
        completed = {i["id"] for i in committed if i["status"] == "completed"}
        for item in sorted(committed, key=lambda i: i["id"]):
            if request.get("target_item", item["id"]) != item["id"]:
                continue
            recovering = item.get("interrupted_candidate", False) and item["status"] == "running"
            if item["status"] != "ready" and not recovering:
                continue
            if item["id"] in request["excluded"]:
                continue
            if item.get("decline_preparation"):
                if request.get("target_item"):
                    with (control / (item["id"] + ".refusals")).open("a") as stream:
                        print(request["target_item"], file=stream)
                return {"items": [], "detail": "The assigned workspace cannot be prepared."}
            if request["epic"]:
                in_epic = item.get("epic") == request["epic"]
                if in_epic == request["outside"]:
                    continue
            if any(dep not in completed for dep in item.get("dependencies", [])):
                continue
            worktree = known.get(item["id"], main.parent / "worktrees" / item["id"])
            branch = "item/" + item["id"]
            if worktree.exists():
                _, local = load(worktree, item["id"])
                if recovering and local["status"] == "running":
                    # Fixture provider reconciles an explicitly recorded stopped attempt.
                    save(worktree, local, "ready")
                elif local["status"] != "ready":
                    continue
                if (
                    item.get("release_target")
                    and local.get("release_target") != item["release_target"]
                ):
                    local["release_target"] = item["release_target"]
                    save(worktree, local, "ready")
            else:
                worktree.parent.mkdir(exist_ok=True)
                git(main, "worktree", "add", "-b", branch, str(worktree), "main")
            selected.append({"id": item["id"], "worktree": str(worktree), "branch": branch})
            if len(selected) == request["limit"]:
                break
        return {"items": selected}
    if action == "epic_complete":
        items = committed_items(main)
        return {
            "complete": all(
                i["status"] == "completed" for i in items if i.get("epic") == request["epic"]
            )
        }
    if action == "reconcile" and (control / "offline-status").exists():
        key = request["target_item"]
        (control / "check-started").touch()
        until = time.monotonic() + 8
        while not (control / "b.started").exists() and time.monotonic() < until:
            time.sleep(0.02)
        assert (control / "b.started").exists()
        _, current = load(main, key)
        current["question"] = "Which environment should this test use?"
        save(main, current, "user-action-required")
        commit(main, "Publish the outstanding environment decision")
        return {"status": "success", "detail": current["question"]}
    _, item = load(root, request["item"]["id"])
    if action == "status" and (control / "offline-status").exists():
        raise RuntimeError("Assignment status service unavailable")
    if action == "status":
        return {"status": item["status"]}
    if action == "failure":
        item.setdefault("failures", []).append(request["reason"])
        save(root, item)
        return {"transient": item.get("retryable", True)}
    if action == "escalate":
        if item.get("mode") == "repeat_failure":
            (control / "question-requested").touch()
            if not (control / "allow-question").exists():
                raise OSError("Decision service temporarily unavailable")
            existing = next(i for i in committed_items(main) if i["id"] == item["id"])
            if existing["status"] == "user-action-required":
                return {"status": "user_action_required", "detail": existing["question"]}
        _, attempted = load(Path(request["item"]["worktree"]), item["id"])
        item["failures"] = attempted.get("failures", [])
        item["reason"] = request["reason"]
        item["question"] = "Which validation target should the next attempt use?"
        save(main, item, "user-action-required")
        commit(main, "Publish question about failed attempt")
        if item.get("mode") == "repeat_failure":
            (control / "question-committed").touch()
            time.sleep(30)  # Interrupt after publication and before acknowledgement.
        return {"status": "user_action_required", "detail": item["question"]}
    if action == "hold":
        item["hold_reason"] = request["reason"]
        item["hold_authority"] = request["authority"]
        save(root, item, "holding")
        commit(root, "Hold failed item")
        return {"updated": True}
    raise ValueError(action)


def development(request, root, main, control):
    identity = request["item"]["id"]
    assert git(root, "branch", "--show-current") == request["item"]["branch"]
    _, item = load(root, identity)
    count_path = control / f"{identity}.attempts"
    attempt = int(count_path.read_text()) + 1 if count_path.exists() else 1
    count_path.write_text(str(attempt))
    save(root, item, "running")
    mode = item.get("mode", "success")
    print(f"Delivering {identity}, attempt {attempt}", flush=True)
    if mode in {"interrupted", "restart"} and attempt == 1:
        (root / "partial.txt").write_text("cannot resume" if mode == "restart" else "continue me")
        (root / "unrelated.txt").write_text("preserve me")
        sys.exit(3)
    if mode in {"interrupted", "restart"}:
        assert "previously started but interrupted" in request["instruction"]
        assert (root / "unrelated.txt").read_text() == "preserve me"
        if mode == "restart":
            assert "preserve unrelated" in request["instruction"]
            (root / "partial.txt").unlink()
        else:
            assert (root / "partial.txt").read_text() == "continue me"
            (root / "partial.txt").write_text("resumed")
    if mode == "checkpoint":
        if attempt == 1:
            (root / "first-part.txt").write_text("verified partial work")
            git(root, "add", "backlog", "first-part.txt")
            git(root, "commit", "-m", "Complete and verify first part")
            return {
                "status": "checkpoint",
                "detail": git(root, "rev-parse", "HEAD") + " Complete second part",
            }
        assert "Complete second part" in request["instruction"]
        assert (root / "first-part.txt").read_text() == "verified partial work"
    if mode == "repeat_failure":
        save(root, item, "ready")
        if item.get("release_target") == "staging":
            if (control / "target-retry").exists():
                (control / "authorized-retry-started").touch()
                time.sleep(30)
            (control / "target-retry").touch()
        if attempt == 2 and not (control / "resume-retry").exists():
            (control / "retry-started").touch()
            time.sleep(30)
        return {"status": "failed", "transient": True, "detail": "Release target unavailable"}
    if mode == "timeout":
        time.sleep(30)
    if mode == "controlled":
        (control / f"{identity}.started").write_text(str(os.getpid()))
        release = control / f"{identity}.release"
        while not release.exists():
            time.sleep(0.02)
        print(f"Resuming {identity} after release", flush=True)
    if mode == "failure" or (mode == "transient" and attempt == 1):
        return {"status": "failed", "transient": mode == "transient", "detail": "fixture failure"}
    if mode == "user_action":
        item["question"] = "Human user: supply the acceptance example."
        save(root, item, "user-action-required")
        commit(root, "Record question for human user")
        return {"status": "user_action_required"}
    products = root / "products"
    products.mkdir(exist_ok=True)
    (products / f"{identity}.txt").write_text("bad" if mode == "bad_merge" else "verified")
    if mode in {"blocking_defect", "unrelated_defect"}:
        defect = {
            "id": identity + "-defect",
            "status": "ready",
            "evidence": "Discovered by test agent",
        }
        save(root, defect)
        if mode == "blocking_defect":
            (products / f"{defect['id']}.txt").write_text("verified")
            save(root, defect, "completed")
    save(root, item, "awaiting-merge")
    time.sleep(item.get("commit_delay", 0))
    # Stage only owned paths; unrelated work remains local.
    git(root, "add", "backlog", "products")
    if mode == "interrupted":
        git(root, "add", "partial.txt")
    git(root, "commit", "-m", f"Deliver {identity}")
    return {"status": "success"}


def reconcile_dependencies(request, main):
    """Test provider implements the requested lifecycle; production agents own this policy."""
    if not request.get("target_item"):
        assert "ALL prerequisites" in request["instruction"]
        assert "even when nothing can be merged" in request["instruction"]
    items = {item["id"]: item for item in committed_items(main)}

    def invalid(identity, ancestors):
        if identity in ancestors or identity not in items:
            return True
        item = items[identity]
        if item["status"] == "completed":
            return False
        if item["status"] in {"holding", "user-action-required", "cancelled"}:
            return True
        if item["status"] == "blocked" and item.get("blocker") != "dependencies":
            return True
        return any(invalid(dep, ancestors | {identity}) for dep in item.get("dependencies", []))

    for identity, item in items.items():
        if request.get("target_item") and request["target_item"] not in item.get(
            "dependencies", []
        ):
            continue
        if item["status"] not in {"ready", "waiting", "blocked"}:
            continue
        if item["status"] == "blocked" and item.get("blocker") != "dependencies":
            continue
        dependencies = item.get("dependencies", [])
        if invalid(identity, set()):
            target = "blocked"
        elif any(items[dep]["status"] != "completed" for dep in dependencies):
            target = "waiting"
        else:
            target = "ready"
        if target != item["status"]:
            save(main, item, target)
            git(main, "add", "--", "backlog")
            git(main, "commit", "-m", f"Dependency state {identity}: {target}")


def merge(request, root, main, control):
    lock = control / "merge.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise AssertionError("Overlapping merge agents") from None
    try:
        reconcile_dependencies(request, main)
        for line in git(main, "worktree", "list", "--porcelain").splitlines():
            if not line.startswith("worktree "):
                continue
            worktree = Path(line.removeprefix("worktree "))
            if worktree == main:
                continue
            for path in sorted((worktree / "backlog" / "awaiting-merge").glob("*.json")):
                branch = git(worktree, "branch", "--show-current")
                candidate = git(main, "rev-parse", branch)
                relative = path.relative_to(worktree).as_posix()
                try:
                    item = json.loads(git(main, "show", f"{candidate}:{relative}"))
                except subprocess.CalledProcessError:
                    continue  # The working-tree status has not been committed yet.
                if request.get("target_item", item["id"]) != item["id"]:
                    continue
                if item["id"] in request.get("excluded", []):
                    continue
                if not item.get("approved", True):
                    continue
                if (main / "backlog" / "completed" / path.name).exists():
                    continue
                before = git(main, "rev-parse", "HEAD")
                git(main, "merge", "--no-ff", "--no-commit", candidate)
                test = subprocess.run(
                    [sys.executable, str(main / "check.py")], cwd=main, check=False
                )
                if test.returncode:
                    git(main, "merge", "--abort")
                    assert git(main, "rev-parse", "HEAD") == before
                    (control / "merge-rejected").write_text(item["id"])
                    return {"status": "failed", "detail": "Combined tests failed"}
                save(main, item, "completed")
                commit(main, f"Integrate {item['id']} after combined tests")
                reconcile_dependencies(request, main)
        return {"status": "success"}
    finally:
        lock.rmdir()


def main():
    request = json.loads(Path(os.environ["HARNESS_REQUEST"]).read_text())
    root = Path.cwd()
    settings = json.loads((root / "fixture.json").read_text())
    main, control = Path(settings["main"]), Path(settings["control"])
    result = {"access": access, "development": development, "merge": merge}[request["role"]](
        request, root, main, control
    )
    destination = Path(os.environ["HARNESS_RESULT"])
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(result))
    temporary.replace(destination)


if __name__ == "__main__":
    main()
