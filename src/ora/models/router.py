"""Choose the pinned native provider without a model or credential fallback."""

from __future__ import annotations

from pathlib import Path

from .gemini import GeminiSelectedAdapter
from .groq import CallConfiguration, GroqSelectedAdapter, ModelPreflightError, PreparedCall
from .openrouter import OpenRouterSelectedAdapter


class SelectedModelAdapter:
    """Route each durable call solely by its saved provider selection."""

    def __init__(self, root: Path) -> None:
        self.groq = GroqSelectedAdapter(root)
        self.gemini = GeminiSelectedAdapter(root)
        self.openrouter = OpenRouterSelectedAdapter(root)

    def prepare(self, configuration: CallConfiguration, **kwargs) -> PreparedCall:
        if configuration.provider == "groq":
            return self.groq.prepare(configuration, **kwargs)
        if configuration.provider == "gemini":
            return self.gemini.prepare(configuration, **kwargs)
        if configuration.provider == "openrouter":
            return self.openrouter.prepare(configuration, **kwargs)
        raise ModelPreflightError("Saved model provider is unsupported")

    def invoke(self, prepared: PreparedCall):
        if prepared.provider == "groq":
            return self.groq.invoke(prepared)
        if prepared.provider == "gemini":
            return self.gemini.invoke(prepared)
        if prepared.provider == "openrouter":
            return self.openrouter.invoke(prepared)
        raise ModelPreflightError("Saved model provider is unsupported")

    def invoke_with_raw(self, prepared: PreparedCall):
        if prepared.provider == "groq":
            return self.groq.invoke_with_raw(prepared)
        if prepared.provider == "gemini":
            return self.gemini.invoke_with_raw(prepared)
        if prepared.provider == "openrouter":
            return self.openrouter.invoke_with_raw(prepared)
        raise ModelPreflightError("Saved model provider is unsupported")
