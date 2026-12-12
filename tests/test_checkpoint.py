"""Keep model-facing checkpoint entries consistent with committed-evidence validation."""

import copy
import subprocess

import pytest
from pydantic_core import SchemaValidator, ValidationError

from backlog_harness.checkpoint import handoff_schema, validate_handoff


@pytest.mark.parametrize(
    "entry", ["", "   ", "line\nbreak", "verified\n", "nul\x00entry", "x" * 481]
)
def test_model_schema_rejects_entries_that_would_strand_checkpoint(entry, tmp_path):
    packet = {"completed": [entry], "remaining": [], "evidence": [], "outcomes": []}
    with pytest.raises(ValueError, match="Invalid checkpoint entry"):
        validate_handoff(packet, tmp_path, "unused")
    text = handoff_schema()["anyOf"][1]["properties"]["completed"]["items"]
    # Exercise the SDK dependency's Rust regex dialect, including its absolute-end anchor.
    validator = SchemaValidator(
        {
            "type": "str",
            "min_length": text["minLength"],
            "max_length": text["maxLength"],
            "pattern": text["pattern"],
        }
    )
    with pytest.raises(ValidationError):
        validator.validate_python(entry)


def test_outcome_evidence_requires_committed_file_not_explanatory_prose(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-b", "feature")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Checkpoint test")
    (tmp_path / "source-review.json").write_text('{"result":"accepted"}')
    git("add", "source-review.json")
    git("commit", "-m", "Retain review")
    packet = {
        "completed": ["Collector verified"],
        "remaining": ["Integrate accounting"],
        "evidence": ["source-review.json"],
        "outcomes": [{"kind": "fix_verified", "id": "collector", "evidence": "source-review.json"}],
    }
    validate_handoff(packet, tmp_path, git("rev-parse", "HEAD"))
    invalid = copy.deepcopy(packet)
    invalid["outcomes"][0]["evidence"] = "Linked item; source candidate passed independent review"
    with pytest.raises(ValueError, match="missing or is not a committed regular file"):
        validate_handoff(invalid, tmp_path, git("rev-parse", "HEAD"))
    fields = handoff_schema()["anyOf"][1]["properties"]
    assert fields["outcomes"]["items"]["properties"]["evidence"] == fields["evidence"]["items"]
    assert all(field["maxItems"] == 16 for field in fields.values())
