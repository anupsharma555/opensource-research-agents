"""Free-tier Gemini credential domains and operator-verified project limits.

Key bytes remain in environment variables. Two keys qualify for failover only
when this private configuration pins distinct, verified Google projects.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)
GEMINI_CREDENTIAL_ENV_NAMES = {
    "primary": "GEMINI_API_KEY",
    "backup": "GEMINI_API_KEY_BACKUP",
}
PROFILE_CONFIG_PATH = ".local/gemini-credential-profiles.json"


class GeminiProfileError(ValueError):
    """The saved Gemini route lacks a verified free-tier project binding."""


@dataclass(frozen=True)
class GeminiFreeLimits:
    """A project's observed model limits; input TPM is not output TPM."""

    requests_per_minute: int
    input_tokens_per_minute: int
    requests_per_day: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 1 for value in vars(self).values()):
            raise GeminiProfileError("Gemini free-tier limits must be positive integers")


class GeminiCredentialProfiles:
    """Load a private, nonsecret and explicitly verified primary/backup map."""

    def __init__(self, root: Path) -> None:
        path = Path(root) / PROFILE_CONFIG_PATH
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._profiles: dict[str, dict] = {}
            return
        except (OSError, UnicodeError, ValueError) as exc:
            raise GeminiProfileError("Cannot read local Gemini profile configuration") from exc
        if (not isinstance(config, dict) or set(config) != {"version", "model", "profiles"}
                or config["version"] != 1 or config["model"] != GEMINI_MODEL
                or not isinstance(config["profiles"], dict)
                or set(config["profiles"]) != set(GEMINI_CREDENTIAL_ENV_NAMES)):
            raise GeminiProfileError("Gemini profile configuration has an invalid shape")
        profiles = {}
        for name, item in config["profiles"].items():
            if (not isinstance(item, dict) or set(item) != {
                    "project_id", "project_number", "quota_domain",
                    "project_verified", "free_tier_verified", "enabled", "limits",
                } or type(item["project_id"]) is not str
                    or not re.fullmatch(r"[a-z][a-z0-9-]{4,62}", item["project_id"])
                    or type(item["project_number"]) is not str
                    or not re.fullmatch(r"[1-9][0-9]{5,20}", item["project_number"])
                    or type(item["quota_domain"]) is not str
                    or not re.fullmatch(r"gemini-[a-z0-9_-]{1,58}", item["quota_domain"])
                    or item["project_verified"] is not True
                    or item["free_tier_verified"] is not True
                    or type(item["enabled"]) is not bool
                    or not isinstance(item["limits"], dict)
                    or set(item["limits"]) != set(GeminiFreeLimits.__dataclass_fields__)):
                raise GeminiProfileError(f"Gemini {name} project binding is unverified")
            limits = GeminiFreeLimits(**item["limits"])
            profiles[name] = {**item, "limits": limits}
        if (profiles["primary"]["project_id"] == profiles["backup"]["project_id"]
                or profiles["primary"]["project_number"] == profiles["backup"]["project_number"]
                or profiles["primary"]["quota_domain"] == profiles["backup"]["quota_domain"]):
            raise GeminiProfileError("Gemini failover needs two distinct verified projects")
        self._profiles = profiles

    def selection(self, name: str) -> dict[str, str]:
        if name not in self._profiles:
            raise GeminiProfileError("Selected Gemini free-tier credential is not configured")
        return {"credential_profile": name,
                "quota_domain": self._profiles[name]["quota_domain"]}

    def limits(self, name: str) -> GeminiFreeLimits:
        self.selection(name)
        return self._profiles[name]["limits"]

    def is_run_enabled(self, name: str, _run_id: str) -> bool:
        return name in self._profiles and self._profiles[name]["enabled"]

    def validate_binding(self, name: str, quota_domain: str) -> None:
        if self.selection(name)["quota_domain"] != quota_domain:
            raise GeminiProfileError("Saved Gemini project binding changed")

    def verified_failover_target(self, name: str) -> dict[str, str] | None:
        if name not in GEMINI_CREDENTIAL_ENV_NAMES:
            raise GeminiProfileError("Unknown Gemini credential profile")
        other = "backup" if name == "primary" else "primary"
        return self.selection(other) if self._profiles.get(other, {}).get("enabled") else None

    def scopes(self) -> tuple[str, ...]:
        return tuple(sorted(item["quota_domain"] for item in self._profiles.values()))
