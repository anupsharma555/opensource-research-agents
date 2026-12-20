# General web discovery

## Choose a search route

- Honor no-external-search limits. Prefer permitted saved sources, known URLs and exact DOI/PMID routes.
- `search_saved_passages` and `search_evidence_library` stay local. Library results are metadata and peer notes, not inspected evidence. Select an `entry_id`, then inspect its permitted copy with `read_source_window`.
- Request `search_web` with the information need. Use `mode="quick"` for one gap or `mode="research"` for complementary questions or counterevidence. Research allows ten queries per call, with no fixed lifetime cap.

## Coordinate and read results

- Consider `read_research_activity` before substantial rounds. Identical requests can share provider work while peers keep independent views and interpretations. Use distinct queries for distinct questions and `refresh=true` for fresh provider work.
- Read `read_search_results` with `wait=true` to avoid polling. Cancel unneeded pending work.

## Verify candidates

- Snippets and empty/404 results are diagnostics. Use `fetch_source`, then `read_source_window` before citing. Preserve versions, uncertainty and counterevidence.
- Explicitly request `browser_search` for Groq browsing. Use `render_source` after ordinary extraction.
