"""Pinned OpenRouter OSS route; the paid lane stays disabled until selected."""

from __future__ import annotations

import json
import os
from pathlib import Path

OPENROUTER_MODEL = "openai/gpt-oss-120b"
OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_PROFILE_PATH = ".local/openrouter-credential-profiles.json"
OPENROUTER_KEY_ENV = "OPENROUTER_API_KEY"
DEFAULT_QUOTA_DOMAIN = "openrouter-primary"


class OpenRouterProfileError(ValueError):
    """The saved route lacks a valid local OpenRouter selection."""


class OpenRouterCredentialProfiles:
    """One paid OSS key with a nonsecret, explicitly enabled local route."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        path = self.root / OPENROUTER_PROFILE_PATH
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {"version": 1, "model": OPENROUTER_MODEL,
                      "primary": {"enabled": False,
                                  "quota_domain": DEFAULT_QUOTA_DOMAIN,
                                  "requests_per_minute": 10,
                                  "max_input_tokens": 50_000,
                                  "max_completion_tokens": 10_000}}
        except (OSError, UnicodeError, ValueError) as exc:
            raise OpenRouterProfileError("Cannot read local OpenRouter profile") from exc
        primary = config.get("primary") if isinstance(config, dict) else None
        if (not isinstance(config, dict) or set(config) != {"version", "model", "primary"}
                or config["version"] != 1 or config["model"] != OPENROUTER_MODEL
                or not isinstance(primary, dict)
                or set(primary) != {"enabled", "quota_domain", "requests_per_minute",
                                    "max_input_tokens", "max_completion_tokens"}
                or type(primary["enabled"]) is not bool
                or primary["quota_domain"] != DEFAULT_QUOTA_DOMAIN
                or any(type(primary[key]) is not int or primary[key] < 1
                       for key in ("requests_per_minute", "max_input_tokens",
                                   "max_completion_tokens"))
                or primary["max_input_tokens"] + primary["max_completion_tokens"]
                > 131_072):
            raise OpenRouterProfileError("OpenRouter profile must pin a bounded OSS route")
        self.primary = primary

    def selection(self, name: str) -> dict[str, str]:
        if name != "primary":
            raise OpenRouterProfileError("Only the Primary OpenRouter key is configured")
        return {"credential_profile": "primary",
                "quota_domain": self.primary["quota_domain"]}

    def validate_binding(self, name: str, quota_domain: str) -> None:
        if self.selection(name)["quota_domain"] != quota_domain:
            raise OpenRouterProfileError("Saved OpenRouter account route changed")

    def is_run_enabled(self, name: str, _run_id: str) -> bool:
        return name == "primary" and self.primary["enabled"]

    def limits(self) -> dict[str, int]:
        return {key: self.primary[key] for key in (
            "requests_per_minute", "max_input_tokens", "max_completion_tokens"
        )}

    def key(self) -> str | None:
        value = os.environ.get(OPENROUTER_KEY_ENV, "").strip()
        if not value:
            try:
                lines = (self.root / ".env").read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                lines = []
            for line in lines:
                name, separator, candidate = line.partition("=")
                if separator and name.strip() == OPENROUTER_KEY_ENV:
                    value = candidate.strip().strip('"').strip("'")
                    break
        return value if value and all(33 <= ord(char) <= 126 for char in value) else None
