"""Serialize provider invocations sharing one configured harness state directory."""

import asyncio
import fcntl
import hashlib
import json
import os
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path


@asynccontextmanager
async def _lock(path, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        while True:
            try:
                fcntl.flock(stream, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


@asynccontextmanager
async def provider_lock(state, item=None):
    gate = Path(state) / "provider.lock"
    if not item:
        async with _lock(gate, fcntl.LOCK_EX):
            yield
        return
    key = hashlib.sha256(item.encode()).hexdigest()
    item_path = Path(state) / "item-locks" / key
    async with _lock(item_path, fcntl.LOCK_EX), _lock(gate, fcntl.LOCK_SH):
        yield


class CoordinationUnavailable(RuntimeError):
    """No compatible runner currently owns the configured provider coordination lease."""


PROTOCOL = "delivery-actions-v1"
SUBMISSION_PROTOCOL = "human-submissions-v1"


def decision_protocols(config):
    provider = config.get("work_item_provider", {})
    if provider.get("type") != "file":
        return []
    return [
        protocol
        for key, protocol in (
            ("delivery_action_command", PROTOCOL),
            ("human_submission_command", SUBMISSION_PROTOCOL),
        )
        if provider.get(key)
    ]


def require_coordinator(config, protocol=None, *, allow_stopped=False):
    """An old runner cannot satisfy this check merely by leaving files behind."""
    path = Path(config["state"]) / "provider-coordination.lock"
    try:
        with path.open("r+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                owner = json.load(stream)
                if (
                    isinstance(owner, dict)
                    and owner.get("version") == 1
                    and owner.get("project") == config["project"]
                ):
                    protocols = owner.get("decision_protocols", [])
                    if not isinstance(protocols, list):
                        protocols = []
                    if protocol is None or protocol in protocols:
                        return protocols
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
                if allow_stopped:
                    return []
    except FileNotFoundError:
        if allow_stopped:
            return []
    except (OSError, ValueError):
        pass
    raise CoordinationUnavailable("A live runner with shared provider coordination is required")


@contextmanager
def coordinator(config):
    """Hold a local capability lease for the sole upgraded runner's lifetime."""
    path = Path(config["state"]) / "provider-coordination.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CoordinationUnavailable(
                "Another coordinated runner owns this state directory"
            ) from None
        stream.seek(0)
        stream.truncate()
        json.dump(
            {
                "version": 1,
                "project": config["project"],
                "pid": os.getpid(),
                "decision_protocols": decision_protocols(config),
            },
            stream,
        )
        stream.flush()
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)
