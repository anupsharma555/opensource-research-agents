"""Dated skill snapshots preserve exact package bytes for later comparisons."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "name",
    [
        "evidence_linking",
        "study_appraisal",
        "general_web_discovery",
        "task_planning",
        "publication_review",
        "research_action_review",
    ],
)
def test_current_package_has_exact_dated_snapshot(name: str) -> None:
    package = ROOT / "runtime_skills" / name
    manifest = json.loads((package / "manifest.json").read_text())
    snapshots = list((package / "revisions").glob(f"????-??-??-v{manifest['version']}"))
    assert snapshots
    for snapshot in snapshots:
        date.fromisoformat(snapshot.name[:10])
    assert any(
        all((snapshot / filename).read_bytes() == (package / filename).read_bytes()
            for filename in ("manifest.json", "CONCISE.md", "RICH.md", "example.json"))
        for snapshot in snapshots
    )


def test_prior_planning_v2_snapshot_is_distinct_and_versioned() -> None:
    package = ROOT / "runtime_skills/task_planning"
    prior = package / "revisions/2026-11-11-v2.0.0"
    old_manifest = json.loads((prior / "manifest.json").read_text())
    assert old_manifest["version"] == "2.0.0"
    assert (prior / "CONCISE.md").read_bytes() != (package / "CONCISE.md").read_bytes()
