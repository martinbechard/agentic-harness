"""Compact worker handoffs. Only committed regular files can support progress claims."""

import json
import subprocess
from pathlib import PurePosixPath

KINDS = ("occurrence_resolved", "fix_verified", "handoff_accepted")
FIELDS = ("completed", "remaining", "evidence", "outcomes")


def handoff_schema():
    text = {
        "type": "string",
        "minLength": 1,
        "maxLength": 480,
        "pattern": r"^[^\n\u0000]*[^\s\u0000][^\n\u0000]*\z",
    }
    evidence = {
        **text,
        "description": "One literal repository-relative path to a regular file committed at the "
        "checkpoint revision. Never prose, a URL, a commit ID or an empty placeholder.",
    }
    outcome = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "id": text,
            "evidence": evidence,
        },
        "required": ["kind", "id", "evidence"],
    }
    return {
        "anyOf": [
            {"type": "null"},
            {
                "type": "object",
                "additionalProperties": False,
                "required": list(FIELDS),
                "properties": {
                    name: {
                        "type": "array",
                        "maxItems": 16,
                        "items": outcome
                        if name == "outcomes"
                        else evidence
                        if name == "evidence"
                        else text,
                    }
                    for name in FIELDS
                },
            },
        ]
    }


def validate_handoff(packet, workspace, revision):
    if packet is None:
        return
    if (
        not isinstance(packet, dict)
        or set(packet) != set(FIELDS)
        or len(json.dumps(packet, ensure_ascii=False).encode()) > 8192
        or any(not isinstance(rows, list) or len(rows) > 16 for rows in packet.values())
    ):
        raise ValueError("Invalid checkpoint handoff shape or size")
    refs = set()
    for key, rows in packet.items():
        for row in rows:
            if key == "outcomes":
                if (
                    not isinstance(row, dict)
                    or set(row) != {"kind", "id", "evidence"}
                    or row["kind"] not in KINDS
                ):
                    raise ValueError("Invalid checkpoint outcome")
                strings = [row["id"], row["evidence"]]
            else:
                strings = [row]
            if any(
                not isinstance(s, str) or not s.strip() or len(s) > 480 or "\n" in s or "\x00" in s
                for s in strings
            ):
                raise ValueError("Invalid checkpoint entry")
            if key in {"outcomes", "evidence"}:
                refs.add(strings[-1])
    if not refs:
        return
    if any(
        PurePosixPath(ref).is_absolute()
        or ".." in PurePosixPath(ref).parts
        or str(PurePosixPath(ref)) != ref
        for ref in refs
    ):
        raise ValueError("Checkpoint evidence must be repository-relative")
    tree = subprocess.run(
        [
            "git",
            "-C",
            workspace,
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            revision,
            "--",
            *sorted(refs),
        ],
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout
    files = {
        name.decode()
        for line in tree.split(b"\0")
        if line
        for mode, name in [line.split(b"\t", 1)]
        if mode.startswith((b"100644 blob ", b"100755 blob "))
    }
    if files != refs:
        raise ValueError("Checkpoint evidence is missing or is not a committed regular file")
