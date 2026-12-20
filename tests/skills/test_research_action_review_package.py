"""Validate the instruction-only research-action package and its dated snapshot."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ora.skills.registry import _load_skill

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "runtime_skills/research_action_review"
SNAPSHOT = PACKAGE / "revisions/2026-11-11-v1.0.0"


def test_package_loads_without_helper_and_snapshot_matches() -> None:
    skill = _load_skill(ROOT, PACKAGE / "manifest.json")
    assert (skill.skill_id, skill.version, skill.helper) == (
        "research-action-review", "1.0.0", None,
    )
    manifest = skill.manifest
    assert manifest["instruction_only"] is True
    assert manifest["required_capabilities"] == []

    for name in ("manifest.json", "CONCISE.md", "RICH.md", "example.json"):
        assert (PACKAGE / name).read_bytes() == (SNAPSHOT / name).read_bytes()
    for variant in ("concise", "rich"):
        spec = manifest["instruction_variants"][variant]
        assert hashlib.sha256((ROOT / spec["path"]).read_bytes()).hexdigest() == spec["sha256"]
    example_spec = manifest["example"]
    assert hashlib.sha256((ROOT / example_spec["path"]).read_bytes()).hexdigest() == example_spec["sha256"]

    example = json.loads((PACKAGE / "example.json").read_text())
    assert example["synthetic"] is True
    assert [item["step"] for item in example["illustrative_sequence"]] == [
        "authorized_action", "host_returned_error", "adjusted_action",
        "host_returned_result", "source_support_check",
    ]
