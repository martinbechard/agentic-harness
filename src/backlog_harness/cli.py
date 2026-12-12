"""Foreground harness with human pause/resume controls."""

import argparse
import asyncio
import json
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import yaml

from .control import SchedulingControl
from .decision import prepare, submit, submit_delivery
from .engine import Harness
from .human_submission import submit as submit_human
from .log_storage import EVENT_LIMIT, append_bounded, log_lock, replace_bytes
from .process import Agents
from .provider_lock import (
    PROTOCOL,
    SUBMISSION_PROTOCOL,
    CoordinationUnavailable,
    coordinator,
    decision_protocols,
    require_coordinator,
)
from .work_item_provider import FileWorkItemProvider, GitCommitWatch, configured_provider


class Events:
    """Write every activity to the console, JSONL log, and OTLP JSON log export."""

    def __init__(self, root, level="INFO"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.run = uuid.uuid4().hex
        self.level = level

    def __call__(self, event, *, level="INFO", **fields):
        severity = {"DEBUG": 5, "INFO": 9, "ERROR": 17}
        if event == "heartbeat":
            current = {
                "timeUnixNano": str(time.time_ns()),
                "event": event,
                "run": self.run,
                **fields,
            }
            replace_bytes(self.root / "heartbeat.json", json.dumps(current).encode())
            return
        if severity[level] < severity[self.level]:
            return
        timestamp = time.time_ns()
        entry = {"event": event, "run": self.run, "level": level, **fields}
        line = json.dumps(entry)
        if len(line.encode()) > 128 * 1024:
            entry = {
                "event": event,
                "run": self.run,
                "level": level,
                "truncated": True,
                "detail": line[:16000],
            }
            line = json.dumps(entry)
        print(line, flush=True)
        activity = json.dumps({"timeUnixNano": str(timestamp), **entry})
        export = {
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "agentic-harness"}}
                        ]
                    },
                    "scopeLogs": [
                        {
                            "scope": {"name": "backlog_harness"},
                            "logRecords": [
                                {
                                    "timeUnixNano": str(timestamp),
                                    "severityNumber": severity[level],
                                    "severityText": level,
                                    "body": {"stringValue": line},
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        with log_lock(self.root):
            for name, record in (
                ("activities.jsonl", activity),
                ("otel.jsonl", json.dumps(export)),
            ):
                append_bounded(
                    self.root / name, (record + "\n").encode(), EVENT_LIMIT, records=True
                )


def load_config(path):
    config = yaml.safe_load(path.read_text())
    allowed = {
        "project",
        "state",
        "access",
        "development",
        "merge",
        "access_timeout",
        "decision_timeout",
        "scheduling",
        "thread_cleanup",
        "log_level",
        "work_item_provider",
        "evidence_dispatch",
        "compact_development",
        "spending_gate",
        "spending_admissions",
        "manual_recovery",
        "model_preflight",
    }
    if not isinstance(config, dict) or set(config) - allowed:
        raise ValueError(
            "Configuration must contain only project, state, agent commands, and timing settings"
        )
    if type(config.get("manual_recovery", False)) is not bool or (
        config.get("manual_recovery") and not config.get("evidence_dispatch")
    ):
        raise ValueError("manual_recovery requires evidence_dispatch")
    if (
        config.get("manual_recovery")
        and config.get("spending_gate")
        and config.get("spending_admissions") is not True
    ):
        raise ValueError("Manual spending supervision requires durable spending_admissions")
    for key in ("project", "state"):
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a directory path")
        expanded = Path(value).expanduser()
        config[key] = str((path.parent / expanded).resolve())
    if not Path(config["project"]).is_dir():
        raise ValueError("project directory does not exist")
    for role in ("access", "development", "merge"):
        command = config.get(role)
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and arg for arg in command)
        ):
            raise ValueError(f"{role} must be a nonempty command argument list")
    for setting in ("access_timeout", "decision_timeout"):
        duration = config.get(setting, 120)
        if type(duration) not in (int, float) or not 0 < duration < float("inf"):
            raise ValueError(f"{setting} must be positive and finite")
    scheduling = config.get("scheduling", {})
    if not isinstance(scheduling, dict) or set(scheduling) - {
        "capacity",
        "timeout",
        "poll_interval",
        "merge_interval",
        "merge_timeout",
        "heartbeat_interval",
        "blocked_interval",
        "unblock_timeout",
    }:
        raise ValueError("Unknown scheduling setting")
    if config.get("log_level", "INFO") not in ("DEBUG", "INFO", "ERROR"):
        raise ValueError("log_level must be DEBUG, INFO, or ERROR")
    cleanup = config.get("thread_cleanup", {})
    if not isinstance(cleanup, dict) or set(cleanup) - {"enabled", "interval", "completed_age"}:
        raise ValueError("Unknown thread_cleanup setting")
    if type(cleanup.get("enabled", True)) is not bool:
        raise ValueError("thread_cleanup.enabled must be boolean")
    for key, default in (("interval", 60), ("completed_age", 300)):
        value = cleanup.get(key, default)
        if type(value) not in (int, float) or not 0 < value < float("inf"):
            raise ValueError(f"thread_cleanup.{key} must be positive and finite")
    if type(config.get("compact_development", False)) is not bool:
        raise ValueError("compact_development must be boolean")
    if type(config.get("evidence_dispatch", False)) is not bool:
        raise ValueError("evidence_dispatch must be boolean")
    if (
        config.get("evidence_dispatch")
        and config.get("work_item_provider", {}).get("type") != "file"
    ):
        raise ValueError("evidence_dispatch requires a file observer supporting dispatch_events")
    if type(config.get("spending_admissions", False)) is not bool:
        raise ValueError("spending_admissions must be boolean")
    if config.get("spending_admissions") and not config.get("spending_gate"):
        raise ValueError("spending_admissions requires spending_gate")
    if "spending_gate" in config:
        gate = config["spending_gate"]
        if not isinstance(gate, str) or not gate.strip() or not config.get("evidence_dispatch"):
            raise ValueError("spending_gate requires a path and named evidence dispatch")
        config["spending_gate"] = str((path.parent / Path(gate).expanduser()).resolve())
    configured_provider(config)
    return config


def check_models(config, path):
    """Validate the configured role catalog before any scheduler operation."""
    if "model_preflight" not in config:
        return
    command = config["model_preflight"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise ValueError("model_preflight must be a nonempty command argument list")
    try:
        result = subprocess.run(
            [*command, str(path.resolve())], timeout=150, stdin=subprocess.DEVNULL, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Model preflight timed out before dispatch") from exc
    if result.returncode or load_config(path) != config:
        raise ValueError("Model preflight failed or configuration changed before dispatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument(
        "--start-paused", action="store_true", help="Await resume before admitting new work"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--epic")
    mode.add_argument("--decision", type=Path, metavar="REQUEST.json")
    parser.add_argument("--decision-phase", choices=("save", "process"))
    mode.add_argument("--decision-capabilities", action="store_true")
    mode.add_argument("--cleanup-once", action="store_true")
    mode.add_argument("--recheck-recovery", metavar="ITEM")
    parser.add_argument("--recheck-revision", help="Exact reviewed native Ready offer revision")
    parser.add_argument("--recheck-reason", help="Exact reviewed native preparation hold reason")
    args = parser.parse_args()
    if args.decision_phase and not args.decision:
        parser.error("--decision-phase requires --decision")
    explicit_recheck = args.recheck_revision is not None or args.recheck_reason is not None
    if explicit_recheck and not (
        args.recheck_recovery and args.recheck_revision and args.recheck_reason
    ):
        parser.error(
            "--recheck-revision and --recheck-reason require each other and --recheck-recovery"
        )
    try:
        config = load_config(args.config)
        supported = decision_protocols(config)
        if args.recheck_recovery:
            from .dispatch_receipts import DispatchReceipts

            store = DispatchReceipts.for_named_recovery(
                config["state"], config.get("evidence_dispatch", False)
            )
            item = args.recheck_recovery
            if explicit_recheck:
                changed = store.recheck_native_preparation(
                    item, args.recheck_revision, args.recheck_reason
                )
            elif any(
                target == item and reason.startswith("Budget held for ")
                for _, target, _, reason in store.manual_interventions()
            ):
                reason = Agents(config, lambda *args, **kwargs: None).item_budget_hold_reason(item)
                if reason:
                    raise ValueError(reason)
                changed = store.recheck_budget_hold(item)
            else:
                changed = store.recheck_parked(item)
            print(json.dumps({"item": args.recheck_recovery, "rearmed": changed}))
            return
        if args.decision_capabilities:
            try:
                live = require_coordinator(config)
            except CoordinationUnavailable:
                live = []
            try:
                require_coordinator(config, PROTOCOL, allow_stopped=True)
                standalone = [PROTOCOL] if PROTOCOL in supported else []
            except CoordinationUnavailable:
                standalone = []
            print(
                json.dumps(
                    {
                        "event": "decision_capabilities",
                        "project": config["project"],
                        "supported_protocols": supported,
                        "standalone_protocols": standalone,
                        "live_coordinator_protocols": live,
                    }
                )
            )
            return
        decision = prepare(args.decision, config) if args.decision else None
        native_submission = (
            decision is not None
            and decision.get("protocol") != PROTOCOL
            and SUBMISSION_PROTOCOL in supported
        )
        if args.decision_phase and not native_submission:
            raise ValueError(
                "--decision-phase requires a human decision and a configured file provider"
            )
        events = Events(config["state"], config.get("log_level", "INFO"))
        if args.cleanup_once:
            from .codex import cleanup_threads

            raise SystemExit(0 if asyncio.run(cleanup_threads(config, events, once=True)) else 1)
        agents = Agents(config, events)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    if decision is not None:
        if decision.get("protocol") == PROTOCOL:
            operation = submit_delivery(config, decision)
        elif native_submission:
            operation = submit_human(agents, decision, args.decision_phase)
        else:
            operation = submit(agents, decision)
        result = asyncio.run(operation)
        events("decision_result", project=config["project"], **result)
        raise SystemExit(
            {
                "applied": 0,
                "already_applied": 0,
                "saved": 1 if result.get("processing") == "failed" else 0,
                "already_resolved": 3,
                "rejected": 3,
                "unknown": 1,
            }[result["status"]]
        )
    try:
        check_models(config, args.config)
        with coordinator(config):
            run_scheduler(config, args, events, agents)
    except KeyboardInterrupt:
        events("exiting")
    except (OSError, ValueError, yaml.YAMLError, CoordinationUnavailable) as exc:
        parser.error(str(exc))


def run_scheduler(config, args, events, agents):
    """Read saved settings under the coordinator lease before admitting any work."""
    configured_capacity = config.get("scheduling", {}).get("capacity", 1)
    scheduling_control = SchedulingControl(config["state"], events.run, configured_capacity)
    scheduling = {**config.get("scheduling", {}), "capacity": scheduling_control.capacity}
    from .dispatch_receipts import DispatchReceipts

    provider = configured_provider(config)
    harness = Harness(
        agents,
        agents.deliver,
        agents.integrate,
        events,
        receipts=DispatchReceipts(config["state"]) if config.get("evidence_dispatch") else None,
        epic=args.epic,
        manual_recovery=config.get("manual_recovery", False),
        scheduling_revision=scheduling_control.revision,
        scheduling_request_id=scheduling_control.request_id,
        work_item_provider=provider,
        provider_timeout=config.get("work_item_provider", {}).get("timeout", 30),
        **scheduling,
    )
    if args.start_paused:
        harness.pause()
    controls = queue.Queue()

    def read_controls():
        for line in sys.stdin:
            controls.put(line.strip())

    threading.Thread(target=read_controls, daemon=True).start()
    events("started", instruction="Human user: enter pause or resume; Ctrl-C exits")

    async def run():
        watch = (
            GitCommitWatch.open(config["project"])
            if isinstance(provider, FileWorkItemProvider)
            else None
        )

        async def control_loop():
            next_check = time.monotonic() + 1
            while True:
                while not controls.empty():
                    command = controls.get_nowait()
                    if command == "pause":
                        harness.pause()
                    elif command == "resume":
                        harness.resume()
                    else:
                        events("unknown_control", instruction="Human user: enter pause or resume")
                if watch and time.monotonic() >= next_check:
                    next_check = time.monotonic() + 1
                    if watch.changed():
                        harness.wake.set()
                        harness.blocked_reported.set()
                await scheduling_control.process(harness)
                await asyncio.sleep(0.05)

        controller = asyncio.create_task(control_loop())
        from .codex import cleanup_threads

        cleaner = asyncio.create_task(cleanup_threads(config, events))
        try:
            await harness.run()
        finally:
            controller.cancel()
            cleaner.cancel()
            await asyncio.gather(controller, cleaner, return_exceptions=True)

    asyncio.run(run())


if __name__ == "__main__":
    main()
