"""Provider-scoped bounds for optional context navigation.

These are selection limits, not model input ceilings. The packet fitter still
measures the complete request and pages optional detail when it cannot fit.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ContextSelectionLimits:
    suggested_source_window_chars: int = 1900
    source_free_reading_copies: int = 2
    saved_passage_routes: int = 4
    search_recap_scan: int = 12
    recent_search_recap: int = 4
    recent_inspection_recap: int = 4
    shared_material_previews: int = 6


GROQ_CONTEXT_SELECTION = ContextSelectionLimits()
OPENROUTER_CONTEXT_SELECTION = ContextSelectionLimits(
    suggested_source_window_chars=12000,
    source_free_reading_copies=8,
    saved_passage_routes=12,
    search_recap_scan=32,
    recent_search_recap=12,
    recent_inspection_recap=12,
    shared_material_previews=12,
)


def context_selection_limits(provider: str | None) -> ContextSelectionLimits:
    return (OPENROUTER_CONTEXT_SELECTION if provider == "openrouter"
            else GROQ_CONTEXT_SELECTION)
