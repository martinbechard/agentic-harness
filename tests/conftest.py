"""Keep subprocess tests on the same source checkout as pytest."""

import os
from pathlib import Path


def pytest_configure():
    source = str(Path(__file__).resolve().parents[1] / "src")
    inherited = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = source + (os.pathsep + inherited if inherited else "")
