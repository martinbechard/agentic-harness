"""Work Item Provider queries and conditional file-provider operations."""

import asyncio
import hashlib
import json
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

from .provider_lock import provider_lock


class GitCommitWatch:
    """A wake hint for file backlogs; the tracker still determines eligibility."""

    def __init__(self, git_dir, common_dir):
        self.git_dir = git_dir
        self.common_dir = common_dir
        self.previous = self.version()

    @classmethod
    def open(cls, project):
        try:
            paths = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(project),
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-dir",
                    "--git-common-dir",
                ],
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).splitlines()
            git_dir, common_dir = (Path(os.fsdecode(path)) for path in paths)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return cls(git_dir, common_dir)

    @staticmethod
    def stamp(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def version(self):
        try:
            with (self.git_dir / "HEAD").open("rb") as stream:
                head = stream.readline(1024).strip()
            if not head.startswith(b"ref: "):
                return head
            ref = Path(os.fsdecode(head[5:]))
            if ref.parts[:1] != ("refs",) or ".." in ref.parts:
                return None
            loose = self.stamp(self.common_dir / ref)
            if loose is not None:
                return head, loose
            return (
                head,
                self.stamp(self.common_dir / "packed-refs"),
                self.stamp(self.common_dir / "reftable/tables.list"),
            )
        except OSError:
            return None

    def changed(self):
        current = self.version()
        if current is None:
            return False
        changed = current != self.previous
        self.previous = current
        return changed


class WorkItemProvider(Protocol):
    async def ready_count(self, *, epic: str | None, outside: bool, excluded: list[str]) -> int:
        """Count eligible Ready work; final selection and reconciliation remain agent-owned."""

    async def blocked_count(self, *, epic: str | None, excluded: list[str]) -> int:
        """Count Blocked items in scope without changing their lifecycle."""


def validate_blocked_items(items, excluded):
    if not isinstance(items, list) or any(
        not isinstance(item, dict)
        or any(
            not isinstance(item.get(k), str) or not item[k].strip()
            for k in ("id", "title", "revision")
        )
        for item in items
    ):
        raise ValueError("Blocked inventory needs an ID, title and revision for each item")
    identities = [item["id"] for item in items]
    if len(set(identities)) != len(identities) or set(identities).intersection(excluded):
        raise ValueError("Blocked inventory contains duplicate or excluded work")
    return items


class FileWorkItemProvider:
    def __init__(
        self,
        project,
        paths,
        layout,
        command,
        blocked_paths=None,
        state=None,
        recovery_command=None,
        delivery_action_command=None,
        human_submission_command=None,
    ):
        self.project, self.paths, self.layout, self.command = project, paths, layout, command
        self.state = state
        self._registered_git_tasks = {}
        self.recovery_command = recovery_command
        self.delivery_action_command = delivery_action_command
        self.human_submission_command = human_submission_command
        self.blocked_paths = blocked_paths or (
            paths if layout == "status-field" else ["backlog/blocked"]
        )

    async def ready_count(self, *, epic, outside, excluded):
        count, _ = await self.ready_selection(epic=epic, outside=outside, excluded=excluded)
        return count

    async def ready_selection(self, *, epic, outside, excluded):
        # The provider owns eligibility. Sharing its observer prevents dashboard/count drift.
        request = {
            "epic": epic,
            "outside": outside,
            "excluded": excluded,
            "paths": self.paths,
            "layout": self.layout,
        }
        return await self.count(request, "ready_count", with_items=True)

    async def blocked_count(self, *, epic, excluded):
        count, _ = await self.blocked_selection(epic=epic, excluded=excluded)
        return count

    async def blocked_selection(self, *, epic, excluded):
        return await self.count(
            {
                "action": "blocked_count",
                "epic": epic,
                "outside": False,
                "excluded": excluded,
                "paths": self.blocked_paths,
                "layout": self.layout,
            },
            "blocked_count",
            with_items=True,
        )

    async def item_status(self, item_id):
        return await self.count({"action": "item_status", "item_id": item_id}, "item_status")

    async def dispatch_events(self, *, epic, outside, excluded, watches=None):
        return await self.count(
            {
                "action": "dispatch_events",
                **({"reconciliation_watches": watches} if watches else {}),
                "epic": epic,
                "outside": outside,
                "excluded": excluded,
                "paths": self.paths,
                "layout": self.layout,
            },
            "dispatch_events",
        )

    async def prepare_ready_assignment(self, item, dispatch_revision, *, binding=None):
        action = "prepare_ready_assignment"
        request = {"action": action, "item_id": item, "dispatch_revision": dispatch_revision}
        if binding is not None:
            request.update(prepared_commit=binding["commit"], prepared_path=binding["path"])
        async with provider_lock(self.state, item):
            result = await self.count(request, action, command=self.recovery_command)
        if result in ({"status": "stale"}, {"status": "preserved"}):
            return result
        if (
            not isinstance(result, dict)
            or set(result) != {"status", "item", "commit", "path"}
            or result["status"] != "prepared"
            or not isinstance(result["commit"], str)
            or not re.fullmatch(r"[a-f0-9]{40}", result["commit"])
            or not isinstance(result["path"], str)
            or not result["path"]
        ):
            raise ValueError("Invalid provider preparation result")
        assignment = result["item"]
        if (
            not isinstance(assignment, dict)
            or set(assignment) != {"id", "worktree", "branch"}
            or assignment["id"] != item
            or any(not isinstance(value, str) or not value for value in assignment.values())
            or not Path(assignment["worktree"]).is_absolute()
        ):
            raise ValueError("Invalid prepared workspace binding")
        return result

    async def registered_assignment(self, item, revision):
        """Return one verified preserved assignment for an exact Ready offer."""
        if not self.recovery_command:
            return None
        evidence = f"Preparation refused for Ready revision {revision}"
        observation = await self.count(
            {
                "action": "observe_recovery",
                "item_id": item,
                "reconciliation": {"evidence": evidence},
            },
            "observe_recovery",
            command=self.recovery_command,
        )
        reconciliation = observation.get("reconciliation")
        facts = reconciliation.get("facts") if isinstance(reconciliation, dict) else None
        if not isinstance(facts, dict):
            return None
        question = facts.get("question")
        pending_question = question is not None and not (
            isinstance(question, dict) and question.get("resolved") is True
        )
        if (
            observation.get("state") != "Ready"
            or observation.get("dispatch_revision") != revision
            or facts.get("state") != "Ready"
            or facts.get("issue") is not None
            or facts.get("diagnostics") != []
            or pending_question
        ):
            return None
        locator = observation.get("primary_locator")
        assignment = observation.get("verified_assignment")
        if (
            not isinstance(locator, dict)
            or set(locator) != {"path", "revision"}
            or locator.get("revision") != observation.get("revision")
            or not isinstance(assignment, dict)
            or set(assignment) != {"branch", "path", "commit", "worktree", "unpublished"}
        ):
            return None
        primary_path = locator.get("path")
        branch = assignment.get("branch")
        checkpoint = assignment.get("path")
        tip = assignment.get("commit")
        workspace = assignment.get("worktree")
        if (
            not isinstance(primary_path, str)
            or not isinstance(branch, str)
            or not branch
            or not re.fullmatch(r"[0-9a-f]{40}", tip or "")
            or not isinstance(checkpoint, str)
            or not isinstance(workspace, str)
            or not Path(workspace).is_absolute()
            or type(assignment.get("unpublished")) is not bool
        ):
            return None
        primary = Path(primary_path)
        checkpoint_path = Path(checkpoint)
        if (
            primary.is_absolute()
            or not primary.parts
            or ".." in primary.parts
            or checkpoint_path.is_absolute()
            or not checkpoint_path.parts
            or ".." in checkpoint_path.parts
        ):
            return None
        if not await self._check_registered_git(item, workspace, branch, tip, checkpoint_path):
            return None
        return {
            "binding": {"id": item, "worktree": workspace, "branch": branch},
            "payload": {
                "primary_locator": primary_path,
                "ready_revision": revision,
                "checkpoint_path": checkpoint,
                "checkpoint_tip": tip,
                "preserve_dirty_work": True,
                "preserve_outstanding_gates": True,
            },
        }

    async def _check_registered_git(self, item, workspace, branch, tip, checkpoint):
        # Cancellation cannot stop a thread. Retain it so a timed-out lookup cannot
        # create an unbounded stream of Git checks on subsequent notifications.
        key = (item, workspace, branch, tip, checkpoint)
        for existing, task in list(self._registered_git_tasks.items()):
            if task.done():
                task.result()
                del self._registered_git_tasks[existing]
        task = self._registered_git_tasks.get(key)
        if task is None:
            if len(self._registered_git_tasks) >= 8:
                raise RuntimeError("Registered workspace validation is at capacity")
            task = asyncio.create_task(
                asyncio.to_thread(
                    self._registered_git_binding, item, workspace, branch, tip, checkpoint
                )
            )
            self._registered_git_tasks[key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._registered_git_tasks.get(key) is task:
                del self._registered_git_tasks[key]

    @staticmethod
    def _has_item_identity(data, item):
        try:
            header = data.decode().partition("\n## ")[0].splitlines()
        except UnicodeDecodeError:
            return False
        return f"Work Item ID: {item}" in header

    def _registered_git_binding(self, item, workspace, branch, tip, checkpoint):
        def git(root, *args):
            return subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True,
                timeout=10,
                check=False,
            )

        workspace_path = Path(workspace)
        try:
            resolved = workspace_path.resolve(strict=True)
            listed = git(self.project, "worktree", "list", "--porcelain", "-z")
            if listed.returncode:
                return False
            registered = False
            for record in listed.stdout.split(b"\0\0"):
                fields = record.split(b"\0")
                expected_path = b"worktree " + os.fsencode(resolved)
                if expected_path in fields:
                    registered = b"branch refs/heads/" + branch.encode() in fields
                    break
            if not registered:
                return False
            branch_check = git(resolved, "symbolic-ref", "HEAD")
            head = git(resolved, "rev-parse", "--show-toplevel", "HEAD")
            if (
                branch_check.returncode
                or branch_check.stdout.decode().strip() != "refs/heads/" + branch
                or head.returncode
            ):
                return False
            root, current = head.stdout.decode().splitlines()
            if Path(root).resolve() != resolved or current != tip:
                return False
            committed = git(resolved, "show", f"{tip}:{checkpoint.as_posix()}")
            working = resolved / checkpoint
            return not (
                committed.returncode
                or not self._has_item_identity(committed.stdout, item)
                or working.is_symlink()
                or not working.is_file()
                or not self._has_item_identity(working.read_bytes(), item)
            )
        except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
            return False

    async def count(self, request, field, *, command=None, with_items=False):
        process = await asyncio.create_subprocess_exec(
            *(command or self.command),
            cwd=self.project,
            env={**os.environ, "BACKLOG_HARNESS_STATE_DIR": self.state}
            if self.state and (with_items or field == "dispatch_events")
            else None,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        reader = asyncio.create_task(process.communicate(json.dumps(request).encode()))
        try:
            output, error = await asyncio.shield(reader)
            if process.returncode:
                raise RuntimeError(f"File Work Item Provider failed: {error.decode().strip()}")
            result = json.loads(output)
            if field in {"delivery_action", "human_submission", "prepare_ready_assignment"}:
                if (
                    not isinstance(result, dict)
                    or set(result) != {field}
                    or not isinstance(result[field], dict)
                ):
                    raise ValueError(f"Invalid {field} response")
                return result[field]
            if field in {
                "observe_recovery",
                "apply_recovery",
                "publish_worker_question",
                "publish_failure_question",
                "record_assignment_failure",
                "check_assignment_retry",
            }:
                if not isinstance(result, dict) or not isinstance(result.get(field), dict):
                    raise ValueError(f"Invalid {field} result")
                value = result[field]
                required = (
                    ["state", "revision"] if field == "observe_recovery" else ["state", "detail"]
                )
                if field == "observe_recovery" and (
                    value.get("state") == "Ready" or value.get("scheduling_issue")
                ):
                    required.append("dispatch_revision")
                if any(
                    not isinstance(value.get(key), str) or not value[key].strip()
                    for key in required
                ):
                    raise ValueError(f"Incomplete {field} result")
                if (
                    field == "record_assignment_failure"
                    and value.get("stale") is not True
                    and type(value.get("transient")) is not bool
                ):
                    raise ValueError("Invalid failure classification")
                if (
                    field in {"record_assignment_failure", "check_assignment_retry"}
                    and value.get("stale") is not True
                ):
                    if (
                        value["state"] not in {"Ready", "Starting", "Running"}
                        or not isinstance(value.get("revision"), str)
                        or not value["revision"].strip()
                    ):
                        raise ValueError(f"Missing confirmed assignment revision in {field}")
                    if (
                        field == "check_assignment_retry"
                        and value["revision"] != request["revision"]
                    ):
                        raise ValueError("Retry admission did not confirm the requested revision")
                if field == "observe_recovery":
                    if "answered_assignment" in value:
                        answer = value["answered_assignment"]
                        fields = (
                            "decision_id",
                            "branch",
                            "checkpoint",
                            "original_request",
                            "answered_request",
                        )
                        if (
                            value["state"] != "Ready"
                            or not isinstance(answer, dict)
                            or any(
                                not isinstance(answer.get(k), str) or not answer[k].strip()
                                for k in fields
                            )
                        ):
                            raise ValueError("Invalid saved answer for the assignment")
                        if "decision" in answer:
                            decision = answer["decision"]
                            if (
                                not isinstance(decision, dict)
                                or set(decision) != {"kind", "answer"}
                                or not (
                                    decision == {"kind": "allow", "answer": None}
                                    or (
                                        decision.get("kind") == "answer"
                                        and isinstance(decision.get("answer"), str)
                                        and bool(decision["answer"].strip())
                                    )
                                )
                                or (
                                    "answer" in answer
                                    and (
                                        decision.get("kind") != "answer"
                                        or answer["answer"] != decision["answer"]
                                    )
                                )
                            ):
                                raise ValueError("Invalid saved choice for the assignment")
                        elif (
                            not isinstance(answer.get("answer"), str)
                            or not answer["answer"].strip()
                        ):
                            raise ValueError("Invalid saved answer for the assignment")
                    if any(
                        key in value and type(value[key]) is not bool
                        for key in ("resumed", "handoff_confirmed", "in_scope")
                    ):
                        raise ValueError("Invalid recovery observation flags")
                    if value.get("resumed") and value["state"] not in (
                        "Ready",
                        "Waiting",
                        "Awaiting Review",
                        "User Action Required",
                    ):
                        raise ValueError("Interrupted recovery did not reach its destination")
                    dependencies = value.get("unfinished_prerequisites", [])
                    if not isinstance(dependencies, list) or any(
                        not isinstance(key, str) or not key.strip() for key in dependencies
                    ):
                        raise ValueError("Invalid observed prerequisites")
                if "stale" in value and type(value["stale"]) is not bool:
                    raise ValueError("Invalid recovery revision acknowledgement")
                return value
            if field == "item_status":
                state = result.get(field) if isinstance(result, dict) else None
                return state.lower().replace(" ", "_") if isinstance(state, str) else None
            if field == "dispatch_events":
                rows = result.get(field) if isinstance(result, dict) else None
                if not isinstance(rows, list) or any(
                    not isinstance(row, list)
                    or len(row) != 3
                    or not all(isinstance(v, str) and v.strip() for v in row)
                    or row[0] not in {"ready", "merge", "unblock", "reconcile", "epic_check"}
                    for row in rows
                ):
                    raise ValueError("Invalid file-provider dispatch events")
                return rows
            if with_items and field == "blocked_count":
                selection_items = None
                if isinstance(result, dict) and "blocked_items" in result:
                    selection_items = validate_blocked_items(
                        result.pop("blocked_items"), request["excluded"]
                    )
                    if len(selection_items) != result.get(field):
                        raise ValueError("Blocked count disagrees with the supplied items")
            elif with_items:
                selection_items = (
                    result.pop("awaiting_integration", []) if isinstance(result, dict) else []
                )
                if not isinstance(selection_items, list) or any(
                    not isinstance(k, str) or not k.strip() for k in selection_items
                ):
                    raise ValueError("Invalid item IDs awaiting integration")
            if (
                not isinstance(result, dict)
                or set(result) != {field}
                or type(result[field]) is not int
                or result[field] < 0
            ):
                raise ValueError(f"File Work Item Provider must return only a nonnegative {field}")
            return (result[field], selection_items) if with_items else result[field]
        finally:
            # A provider may run Git readers; stop/reap the entire group even after parent exit.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            await reader


class GitHubWorkItemProvider:
    def __init__(self, project, repository, ready_label, executable, blocked_label=None):
        self.project, self.repository = project, repository
        self.ready_label, self.executable = ready_label, executable
        self.blocked_label = blocked_label

    async def ready_count(self, *, epic, outside, excluded):
        return await self.count(self.ready_label, epic, outside, excluded)

    async def blocked_count(self, *, epic, excluded):
        if self.blocked_label is None:
            raise ValueError("work_item_provider.blocked_label is required for Blocked counts")
        return await self.count(self.blocked_label, epic, False, excluded)

    async def blocked_items(self, *, epic, excluded):
        if self.blocked_label is None:
            raise ValueError("work_item_provider.blocked_label is required for Blocked recovery")
        return await self.issues(self.blocked_label, epic, False, excluded)

    async def count(self, label, epic, outside, excluded):
        return len(await self.issues(label, epic, outside, excluded))

    async def issues(self, label, epic, outside, excluded):
        query = urlencode({"state": "open", "labels": label, "per_page": 100})
        process = await asyncio.create_subprocess_exec(
            self.executable,
            "api",
            f"repos/{self.repository}/issues?{query}",
            "--paginate",
            "--slurp",
            cwd=self.project,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await process.communicate()
            if process.returncode:
                raise RuntimeError(f"GitHub Work Item Provider failed: {error.decode().strip()}")
            pages = json.loads(output)
            if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
                raise ValueError("GitHub Work Item Provider expected paginated issue arrays")
            identities = {}
            for page in pages:
                for issue in page:
                    if not isinstance(issue, dict) or type(issue.get("number")) is not int:
                        raise ValueError("GitHub Work Item Provider received an invalid issue")
                    if not isinstance(issue.get("html_url", ""), str) or not isinstance(
                        issue.get("milestone") or {}, dict
                    ):
                        raise ValueError(  # noqa: TRY004
                            "GitHub Work Item Provider received invalid issue metadata"
                        )
                    if "pull_request" in issue:
                        continue
                    if epic is not None:
                        milestone = issue.get("milestone") or {}
                        if (milestone.get("title") == epic) == outside:
                            continue
                    number = str(issue["number"])
                    aliases = {number, f"#{number}", f"{self.repository}#{number}"}
                    aliases.add(issue.get("html_url", ""))
                    if not aliases.intersection(excluded):
                        identities[number] = {
                            "id": issue.get("html_url") or f"{self.repository}#{number}",
                            "title": issue.get("title") or f"Issue {number}",
                            "revision": issue.get("updated_at")
                            or hashlib.sha256(
                                json.dumps(issue, sort_keys=True).encode()
                            ).hexdigest(),
                        }
            return list(identities.values())
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


def configured_provider(config) -> WorkItemProvider | None:
    """Select explicitly; repository hosting never implies the work-item provider."""
    settings = config.get("work_item_provider", {"type": "agent"})
    if not isinstance(settings, dict):
        raise ValueError("work_item_provider must be a mapping")  # noqa: TRY004
    kind = settings.get("type")
    allowed = {
        "agent": {"type"},
        "file": {
            "type",
            "paths",
            "layout",
            "timeout",
            "command",
            "blocked_paths",
            "recovery_command",
            "delivery_action_command",
            "human_submission_command",
        },
        "github": {"type", "repository", "ready_label", "executable", "timeout", "blocked_label"},
    }
    if not isinstance(kind, str) or kind not in allowed or set(settings) - allowed[kind]:
        raise ValueError("Unknown work_item_provider type or setting")
    timeout = settings.get("timeout", 30)
    if type(timeout) not in (int, float) or not 0 < timeout < float("inf"):
        raise ValueError("work_item_provider.timeout must be positive and finite")
    if kind == "agent":
        return None
    if kind == "file":
        paths = settings.get("paths", ["backlog/ready"])
        layout = settings.get("layout", "status-folders")
        if layout not in ("status-folders", "status-field"):
            raise ValueError("work_item_provider.layout must be status-folders or status-field")
        if (
            not isinstance(paths, list)
            or not paths
            or not all(isinstance(path, str) and path.strip() for path in paths)
        ):
            raise ValueError("work_item_provider.paths must be a nonempty list of directories")
        command = settings.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and arg for arg in command)
        ):
            raise ValueError(
                "work_item_provider.command must invoke the file provider's eligibility observer "
                "as a nonempty argument list; counting stored Status headers is unsupported"
            )
        for operation in ("delivery_action_command", "human_submission_command"):
            arguments = settings.get(operation)
            if arguments is not None and (
                not isinstance(arguments, list)
                or not arguments
                or not all(isinstance(arg, str) and arg.strip() for arg in arguments)
            ):
                raise ValueError(f"{operation} must be a nonempty argument list")
        recovery = settings.get("recovery_command")
        if recovery is not None and (
            not isinstance(recovery, list)
            or not recovery
            or not all(isinstance(arg, str) and arg.strip() for arg in recovery)
        ):
            raise ValueError("recovery_command must be a nonempty command argument list")
        blocked_paths = settings.get("blocked_paths")
        if blocked_paths is not None and (
            not isinstance(blocked_paths, list)
            or not blocked_paths
            or not all(isinstance(path, str) and path.strip() for path in blocked_paths)
        ):
            raise ValueError(
                "work_item_provider.blocked_paths must be a nonempty list of directories"
            )
        return FileWorkItemProvider(
            config["project"],
            paths,
            layout,
            command,
            blocked_paths,
            config.get("state"),
            recovery,
            delivery_action_command=settings.get("delivery_action_command"),
            human_submission_command=settings.get("human_submission_command"),
        )
    repository = settings.get("repository")
    label = settings.get("ready_label")
    executable = settings.get("executable", "gh")
    if not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise ValueError("work_item_provider.repository must be owner/repository")
    if not isinstance(label, str) or not label.strip() or "," in label:
        raise ValueError("work_item_provider.ready_label must be one nonempty label")
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("work_item_provider.executable must be an executable path or name")
    blocked_label = settings.get("blocked_label")
    if blocked_label is not None and (
        not isinstance(blocked_label, str) or not blocked_label.strip() or "," in blocked_label
    ):
        raise ValueError("work_item_provider.blocked_label must be one nonempty label")
    return GitHubWorkItemProvider(config["project"], repository, label, executable, blocked_label)
