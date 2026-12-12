"""Bound operational logs while retaining structured assignments and results."""

import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

EVENT_LIMIT = 8 * 1024 * 1024
OUTPUT_LIMIT = 1024 * 1024
OUTPUT_COUNT = 32


@contextmanager
def log_lock(root):
    with (root / ".logs.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def replace_bytes(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def append_bounded(path, data, limit, *, records=False):
    """Caller serializes writers. Replace the inode so readers detect rollover."""
    size = path.stat().st_size if path.exists() else 0
    if len(data) > limit:
        raise ValueError("Log record exceeds budget")
    if size + len(data) > limit:
        keep = min(limit // 2, limit - len(data))
        with path.open("rb") as stream:
            stream.seek(max(0, size - keep))
            if records and stream.tell():
                stream.readline(keep)
            tail = stream.read(keep)
        replace_bytes(path, tail + data)
    else:
        with path.open("ab") as stream:
            stream.write(data)


def prune_outputs(root):
    """Retain recent diagnostic output. Active writers lock their request file."""
    outputs = sorted(
        (p for p in root.glob("*/output.log") if re.fullmatch("[a-f0-9]{32}", p.parent.name)),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )
    for path in outputs[OUTPUT_COUNT:]:
        request = path.with_name("request.json")
        if not request.exists():
            continue
        with request.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            path.unlink(missing_ok=True)
