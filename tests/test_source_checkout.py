"""Repository tests and their subprocesses must exercise the same checkout."""

import subprocess
import sys
from pathlib import Path

import backlog_harness


def test_shared_interpreter_uses_candidate_in_parent_and_child(tmp_path):
    expected = Path(__file__).resolve().parents[1] / "src/backlog_harness/__init__.py"
    assert Path(backlog_harness.__file__).resolve() == expected
    child = subprocess.check_output(
        [sys.executable, "-c", "import backlog_harness; print(backlog_harness.__file__)"],
        cwd=tmp_path,
        text=True,
    )
    assert Path(child.strip()).resolve() == expected
