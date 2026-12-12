import json
import subprocess
import sys

import pytest
import yaml

from backlog_harness.cli import Events, load_config


def test_every_activity_has_matching_console_log_and_otel_record(tmp_path, capsys):
    emit = Events(tmp_path)
    emit("dispatched", item="one")
    emit("agent_output", text="agent activity")
    emit(
        "heartbeat",
        monitoring_status="idle",
        interval_seconds=10,
        active_items=[],
        active_invocations=[],
    )
    console = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    logged = [json.loads(line) for line in (tmp_path / "activities.jsonl").read_text().splitlines()]
    otel = [json.loads(line) for line in (tmp_path / "otel.jsonl").read_text().splitlines()]
    assert len(console) == len(logged) == len(otel) == 2
    assert all(row["event"] != "heartbeat" for row in logged)
    beat = json.loads((tmp_path / "heartbeat.json").read_text())
    assert beat["monitoring_status"] == "idle"
    emit("heartbeat", monitoring_status="active")
    assert json.loads((tmp_path / "heartbeat.json").read_text())["monitoring_status"] == "active"
    assert capsys.readouterr().out == ""
    for visible, activity, export in zip(console, logged, otel, strict=True):
        record = export["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        assert record["timeUnixNano"] == activity.pop("timeUnixNano")
        assert json.loads(record["body"]["stringValue"]) == activity == visible


def config(tmp_path):
    return {
        "project": str(tmp_path),
        "state": "state",
        **{role: [sys.executable, "agent.py"] for role in ("access", "development", "merge")},
    }


def test_configuration_paths_are_relative_to_config_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config(tmp_path)))
    assert load_config(path)["state"] == str(tmp_path / "state")


@pytest.mark.parametrize(
    "change",
    [
        {"access": "shell command"},
        {"development": [1]},
        {"project": "/nonexistent-project"},
        {"state": None},
        {"run_item": "one"},
        {"evidence_dispatch": "false"},
        {"evidence_dispatch": True, "work_item_provider": {"type": "agent"}},
        {"access_timeout": 0},
        {"decision_timeout": 0},
        {"scheduling": {"manual_item": "one"}},
    ],
)
def test_invalid_or_retired_configuration_is_rejected(tmp_path, change):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**config(tmp_path), **change}))
    with pytest.raises(ValueError):
        load_config(path)


@pytest.mark.parametrize("module", ["backlog_harness", "backlog_harness.cli"])
def test_retired_commands_are_not_exposed(module):
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    for unsupported in ("run-item", "answer", "dashboard", "reconcile"):
        assert unsupported not in result.stdout
    assert "--epic" in result.stdout


def test_invalid_config_has_clear_cli_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("[]")
    result = subprocess.run(
        [sys.executable, "-m", "backlog_harness", "--config", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Configuration must contain" in result.stderr


@pytest.mark.parametrize("level,expected", [("INFO", 1), ("DEBUG", 2)])
def test_debug_level_filters_all_outputs(tmp_path, capsys, level, expected):
    emit = Events(tmp_path, level)
    emit("thread_archiving", level="DEBUG", thread="one")
    emit("thread_archived", thread="one")
    assert len(capsys.readouterr().out.splitlines()) == expected
    records = [json.loads(s) for s in (tmp_path / "otel.jsonl").read_text().splitlines()]
    assert len(records) == expected
    assert len((tmp_path / "activities.jsonl").read_text().splitlines()) == expected
    record = records[0]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    assert record["severityNumber"] == (5 if level == "DEBUG" else 9)
    assert record["severityText"] == level


@pytest.mark.parametrize(
    "change",
    [
        {"log_level": "TRACE"},
        {"thread_cleanup": False},
        {"thread_cleanup": {"unknown": 1}},
        {"thread_cleanup": {"enabled": "false"}},
        {"thread_cleanup": {"interval": 0}},
        {"thread_cleanup": {"completed_age": -1}},
        {"thread_cleanup": {"interval": float("inf")}},
    ],
)
def test_invalid_cleanup_configuration(tmp_path, change):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**config(tmp_path), **change}))
    with pytest.raises(ValueError):
        load_config(path)


def test_disabled_cleanup_cli_does_not_start_agents(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                **config(tmp_path),
                "thread_cleanup": {"enabled": False},
                "log_level": "DEBUG",
            }
        )
    )
    result = subprocess.run(
        [sys.executable, "-m", "backlog_harness", "--config", str(path), "--cleanup-once"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "thread_cleanup_disabled" in result.stdout
    assert "agent_started" not in result.stdout


def test_blocked_timing_configuration(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {**config(tmp_path), "scheduling": {"blocked_interval": 900, "unblock_timeout": 3600}}
        )
    )
    assert load_config(path)["scheduling"] == {"blocked_interval": 900, "unblock_timeout": 3600}


def test_oversized_recovery_diagnostic_is_bounded_in_both_logs(tmp_path, capsys):
    emit = Events(tmp_path)
    emit("dispatch_error", item="pilot", detail="repeated diagnostic " * 10000)
    console = json.loads(capsys.readouterr().out)
    assert console["truncated"] and len(console["detail"]) == 16000
    activity = json.loads((tmp_path / "activities.jsonl").read_text())
    activity.pop("timeUnixNano")
    exported = json.loads((tmp_path / "otel.jsonl").read_text())
    value = exported["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"]["stringValue"]
    assert json.loads(value) == activity == console


def test_rollover_preserves_whole_records_and_rejects_over_budget_writes(tmp_path):
    from backlog_harness.log_storage import append_bounded

    path = tmp_path / "activity"
    path.write_bytes(b"a long older record\nlast\n")
    append_bounded(path, b"next\n", 25, records=True)
    assert path.read_bytes() == b"last\nnext\n"
    saved = path.read_bytes()
    with pytest.raises(ValueError):
        append_bounded(path, b"x" * 26, 25)
    assert path.read_bytes() == saved
    path.write_bytes(b"12")
    append_bounded(path, b"3456", 4, records=True)
    assert path.read_bytes() == b"3456"
    path.write_bytes(b"long stream")
    append_bounded(path, b"more", 8)
    assert path.read_bytes() == b"reammore"


def test_log_cleanup_preserves_active_requests_and_unowned_outputs(tmp_path, monkeypatch):
    import fcntl
    import os

    from backlog_harness import log_storage

    monkeypatch.setattr(log_storage, "OUTPUT_COUNT", 1)
    for i in range(4):
        folder = tmp_path / f"{i:032x}"
        folder.mkdir()
        output = folder / "output.log"
        output.write_text("diagnostic")
        os.utime(output, (i + 1, i + 1))
        if i != 1:
            (folder / "request.json").touch()
    with (tmp_path / f"{0:032x}" / "request.json").open() as active:
        fcntl.flock(active, fcntl.LOCK_SH)
        log_storage.prune_outputs(tmp_path)
    assert sorted(int(p.parent.name, 16) for p in tmp_path.glob("*/output.log")) == [0, 1, 3]


def test_catalog_check_fails_before_scheduler_on_error_or_changed_config(tmp_path, monkeypatch):
    from backlog_harness import cli

    config = {"model_preflight": [sys.executable, "-c", "pass"]}
    monkeypatch.setattr(cli, "load_config", lambda path: config.copy())
    cli.check_models(config, tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda path: {})
    with pytest.raises(ValueError, match="configuration changed"):
        cli.check_models(config, tmp_path)
    config["model_preflight"][-1] = "raise SystemExit(1)"
    monkeypatch.setattr(cli, "load_config", lambda path: config.copy())
    with pytest.raises(ValueError, match="preflight failed"):
        cli.check_models(config, tmp_path)


def test_revision_drift_wait_is_bounded_and_never_covers_hard_holds(monkeypatch):
    from backlog_harness import engine

    harness = engine.Harness(None, None, None, lambda *args: None)
    now = 5
    monkeypatch.setattr(engine.time, "monotonic", lambda: now)
    reason = "Budget held for a: Canonical item changed after accounting observation"
    assert harness.waiting_for_budget("a", reason)
    assert not harness.waiting_for_budget("a", "Budget held for a: missing_admission")
    now += 61
    assert not harness.waiting_for_budget("a", reason)
    assert not harness.waiting_for_budget("a", None)
    assert harness.waiting_for_budget("a", "Budget held for a: unaccounted_admission")
