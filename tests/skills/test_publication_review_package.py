"""The registered publication-review package has exact, honest instructions."""

from __future__ import annotations

import hashlib
import json

from ora.skills.registry import _load_skill
from tests.mission.test_service import ROOT


def test_publication_review_manifest_and_guidance_are_self_consistent():
    folder = ROOT / "runtime_skills/publication_review"
    manifest = json.loads((folder / "manifest.json").read_text())
    skill = _load_skill(ROOT, folder / "manifest.json")
    assert skill.skill_id == "publication-review" and skill.version == "1.0.0"
    assert skill.helper is None and manifest["instruction_only"] is True
    assert "Save a candidate report" in manifest["purpose"]
    for variant, filename in (("concise", "CONCISE.md"), ("rich", "RICH.md")):
        content = (folder / filename).read_bytes()
        assert manifest["instruction_variants"][variant]["sha256"] == (
            hashlib.sha256(content).hexdigest()
        )
        text = content.decode()
        assert "prepare_draft_review" in text
        assert "not" in text.lower() and "publish" in text.lower()
    example = json.loads((folder / "example.json").read_text())
    assert example["synthetic"] is True
    assert example["schema"] == "ora.runtime_skill.example.v1"
    assert "equivalent" in example["input"]["candidate_draft"]
    assert "does not establish equivalence" in example["illustrative_review"]["unsupported"][0]
